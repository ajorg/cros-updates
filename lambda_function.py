#!/usr/bin/env python3
# Copyright (c) Andrew Jorgensen. All rights reserved.
# SPDX-License-Identifier: MIT
"""Sends notifications of Chrome OS and Googlebook OS updates

Uses the same update service API that a Chromebook uses to check what the
latest version is for a particular update channel / track. Reads configuration
from the environment because it's intended to be used in AWS Lambda, at least
in this form here.

TABLE_NAME should contain the name of a DynamoDB table to store known version
information for your devices.

TOPIC_ARN should contain the ARN of an SNS topic to send notifications to (you
can subscribe to SMS notifications).

DEVICES_JSON should contain a JSON document describing the devices you want
queried.

The format of DEVICES_JSON is like this, so that you can query many:
[
  {
    "appid": "{92A7272A-834A-47A3-9112-E8FD55831660}",
    "track": "stable-channel",
    "board": "kevin-signed-mpkeys",
    "hardware_class": "KEVIN D25-A3E-B2A-O8Y"
  }
]

A Googlebook is described by the brand/product/device its build fingerprint
starts with, like {"fingerprint": "Lenovo/ruby/ruby"}.
"""
from os import environ

# requests is neat and trendy, but it's not in the standard library, so...
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from datetime import date
import json
import re
import csv
from io import TextIOWrapper
from struct import pack, unpack_from
from types import SimpleNamespace

import boto3

# If the protocol changes, keeping these as constants may make updates easier
AUSERVER = environ.get("AUSERVER") or "https://tools.google.com/service/update2"
REQUEST = """<?xml version="1.0" encoding="UTF-8"?>
<request protocol="3.0" ismachine="1">
  <app appid="{appid}" track="{track}" board="{board}" hardware_class="{hardware_class}" delta_okay="false">
    <updatecheck/>
  </app>
</request>"""
VERSION_ATTRIB = "ChromeVersion"
VERSION_XPATH = f".//action[@{VERSION_ATTRIB}]"
EOL_ATTRIB = "_eol_date"
EOL_XPATH = f".//updatecheck[@{EOL_ATTRIB}]"
SECONDS_IN_DAY = 24 * 60 * 60

# Default this to something valid for testing
DEVICES_JSON = (
    environ.get("DEVICES_JSON")
    or """[
  {
    "appid": "{92A7272A-834A-47A3-9112-E8FD55831660}",
    "track": "stable-channel",
    "board": "kevin-signed-mpkeys",
    "hardware_class": "KEVIN D25-A3E-B2A-O8Y"
  },
  {
    "appid": "{C924E0C4-AF80-4B6B-A6F0-DD75EDBCC37C}",
    "track": "stable-channel",
    "board": "reven-signed-mp-v2keys",
    "hardware_class": "REVEN-ANAE A6A-A7I"
  }
]"""
)
DEVICES = json.loads(DEVICES_JSON)

if __name__ != "__main__":
    # Only connect to AWS when used as a module
    TABLE_NAME = environ.get("TABLE_NAME") or "cros-updates"
    TABLE = boto3.resource("dynamodb").Table(TABLE_NAME)

    TOPIC_ARN = (
        # Obviously this default value is in a specific account
        # There's a way to get the ARN from the name, but that's tedious
        environ.get("TOPIC_ARN")
        or "arn:aws:sns:us-west-2:246745595609:cros-updates"
    )
    TOPIC = boto3.resource("sns").Topic(TOPIC_ARN)

# Googlebooks check in with Google Play services, which speaks protobuf
CHECKIN_URL = "https://android.googleapis.com/checkin"
# SHA-1 of nothing: we hold no settings, so we're sent them all
EMPTY_DIGEST = b"1-da39a3ee5e6b4b0d3255bfef95601890afd80709"
SUPPORTED_DEVICES = "https://storage.googleapis.com/play_public/supported_devices.csv"


def varint(value):
    """Encode an int for protobuf, seven bits at a time, low bits first"""
    if value < 0x80:
        return bytes([value])
    return bytes([value & 0x7F | 0x80]) + varint(value >> 7)


def field(number, data):
    """Encode a protobuf field of bytes (ours are all under 128 long)"""
    return bytes([number << 3 | 2, len(data)]) + data


def setting(reply, name):
    """Get a setting from a checkin reply: its name, 0x12, length, value"""
    value = reply.partition(name + b"\x12")[2]
    return value[1 : value[0] + 1]


def googlebook_name(fingerprint):
    """Look up a Googlebook's name in Google Play's supported devices"""
    brand, _, device = fingerprint.split("/")
    wanted = brand.casefold(), device  # brands vary in case, like ASUS
    with urlopen(SUPPORTED_DEVICES) as response:
        for row in csv.DictReader(TextIOWrapper(response, "utf-16")):
            if (row["Retail Branding"].casefold(), row["Device"]) == wanted:
                return row["Marketing Name"]


def request_checkin(fingerprint, item):
    """Check in as a Googlebook running a build Google doesn't know

    Google offers it a full update to the newest build, even one still in
    staged rollout. The identity Google gives us is kept in item, so we check
    in as the same device every time.
    """
    android_id = int(item.get("android_id", 0))
    token = int(item.get("security_token", 0))
    # Each protobuf field starts with its number << 3 | its type: 0 for a
    # varint, 1 for 8 bytes, or 2 for a length and that many bytes
    build = (
        field(1, f"{fingerprint}:0/0/0:user/release-keys".encode())
        + bytes([7 << 3, 0])  # build time 0, so no build is too old to offer
        + field(9, fingerprint.split("/")[2].encode())
    )
    request = (
        bytes([2 << 3])
        + varint(android_id)
        + pack("<BQ", 13 << 3 | 1, token)
        + field(3, EMPTY_DIGEST)
        + field(4, field(1, build))
        + bytes([14 << 3, 3])  # checkin protocol version 3
        # Not in any public .proto, but like "Check for update" it gets a
        # build that's still in staged rollout, whatever the device
        + varint(29 << 3)
        + b"\x01"
    )
    headers = {"Content-Type": "application/x-protobuffer"}
    with urlopen(Request(CHECKIN_URL, request, headers)) as response:
        reply = response.read()

    # Our android_id comes as a setting, and again as field 7 just before the
    # security token, field 8. Stored as strings, they still print as JSON.
    android_id = int(setting(reply, b"android_id"))
    fields_7_8 = pack("<BQB", 7 << 3 | 1, android_id, 8 << 3 | 1)
    (token,) = unpack_from("<Q", reply, reply.index(fields_7_8) + len(fields_7_8))
    item |= {"android_id": str(android_id), "security_token": str(token)}

    # The new build's fingerprint is in the update's metadata, which comes
    # first in the zip, so we needn't download gigabytes to read it
    url = setting(reply, b"update_url").decode()
    with urlopen(Request(url, headers={"Range": "bytes=0-2047"})) as response:
        metadata = response.read()
    # post-build is a fingerprint: brand/product/device:release/build/...
    version = metadata.partition(b"post-build=")[2].split(b"/")[3].decode()
    return SimpleNamespace(version=version, eol=None)


# Googlebooks are kept in the table by their fingerprint
for DEVICE in DEVICES:
    if "fingerprint" in DEVICE:
        DEVICE |= {
            "appid": "googlebook",
            "hardware_class": DEVICE["fingerprint"],
            "name": googlebook_name(DEVICE["fingerprint"]),
        }

# Get chromebook names from the recovery table
RECOVERY = []
for url in (
    "https://dl.google.com/dl/edgedl/chromeos/recovery/recovery2.json",
    "https://dl.google.com/dl/edgedl/chromeos/recovery/cloudready_recovery2.json",
):
    with urlopen(url) as RECOVERY2_JSON:
        RECOVERY.extend(json.load(RECOVERY2_JSON))

for DEVICE in DEVICES:
    for RECORD in RECOVERY:
        if re.fullmatch(RECORD["hwidmatch"], DEVICE["hardware_class"]):
            DEVICE["name"] = RECORD["name"]
            break


def request_update(appid, track, board, hardware_class):
    request = REQUEST.format(
        appid=appid, track=track, board=board, hardware_class=hardware_class
    )
    print(json.dumps({"Request": request}))

    with urlopen(AUSERVER, data=request.encode()) as response:
        data = response.read()
        print(json.dumps({"Response": data.decode(), "Status": response.status}))

    return UpdateResponse(data)


class UpdateResponse:
    """Representation of a chromeOS update response"""

    def __init__(self, data):
        self._root = ElementTree.fromstring(data)

    @property
    def version(self):
        """Get the Chrome version for a chromeOS device"""
        for element in self._root.findall(VERSION_XPATH):
            return element.attrib[VERSION_ATTRIB]

    @property
    def eol(self):
        """Get the EOL date for a chromeOS device"""
        try:
            element = self._root.find(EOL_XPATH)
            _eol_date = element.attrib[EOL_ATTRIB]
        except AttributeError:
            return None
        return date.fromtimestamp(int(_eol_date) * SECONDS_IN_DAY)


def lambda_handler(event, context):
    """AWS Lambda Handler"""
    for device in DEVICES:
        item = TABLE.get_item(
            Key={
                k: v for k, v in device.items() if k in ("appid", "hardware_class")
            }
        )
        print(json.dumps(item.get("Item"), sort_keys=True))
        item = item.get("Item", device)
        if "fingerprint" in device:
            response = request_checkin(device["fingerprint"], item)
        else:
            response = request_update(
                **(
                    {
                        k: device[k]
                        for k in ("appid", "track", "board", "hardware_class")
                    }
                )
            )

        name = device.get(
            "name", device["hardware_class"].split()[0].lower().capitalize()
        )
        print(
            json.dumps(
                {"name": name, "version": response.version, "eol": str(response.eol)}
            )
        )

        old_version = item.get("version")
        if response.version != old_version:
            message = f"{name} updated from {old_version} to {response.version}"
            if response.eol:
                eol = response.eol.strftime("%B %Y")
                message += f" and supported until {eol}"
            TOPIC.publish(Message=message)
            print(json.dumps({"Message": message}))

            item["version"] = response.version
            item["name"] = name
            print(json.dumps(item, sort_keys=True))
            TABLE.put_item(Item=item)


if __name__ == "__main__":
    for device in DEVICES:
        if "fingerprint" in device:
            response = request_checkin(device["fingerprint"], {})
        else:
            response = request_update(
                **(
                    {
                        k: device[k]
                        for k in ("appid", "track", "board", "hardware_class")
                    }
                )
            )
        name = device.get(
            "name", device["hardware_class"].split()[0].lower().capitalize()
        )
        print(
            json.dumps(
                {"name": name, "version": response.version, "eol": str(response.eol)}
            )
        )

        message = f"{name} updated to {response.version}"
        if response.eol:
            eol = response.eol.strftime("%B %Y")
            message += f" and supported until {eol}"
        print(message)
