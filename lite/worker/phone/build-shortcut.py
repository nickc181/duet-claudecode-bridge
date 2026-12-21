#!/usr/bin/env python3
"""Build and sign the iPhone shortcut "Relay text to Duet".

The shortcut takes one incoming text (the Message automation passes it as Shortcut Input)
and POSTs it to the bridge's /phone/text door with the phone key. It reads nothing back.

The key is read from ~/.duet-bridge-lite-phone-token and baked into the signed file, so the
output must never go into git, ~/Documents, or a shared folder. Default output:
~/duet-text-relay/Relay text to Duet.shortcut (mode 600).

Usage: python3 build-shortcut.py --url https://duet-bridge-lite.<your-subdomain>.workers.dev/phone/text [--out PATH] [--unsigned]

NOTE: "Get Name from Sender" below returns the sender's number, not the contact name. If you want
the name, edit the shortcut on the phone: replace that action with "Find Contacts where Phone Numbers
is Shortcut Input.Sender (limit 1)", then "Get Name from Contacts". A Find Contacts filter written in
this plist imports with a blank value, so do that edit by hand after you import the file.
"""
import argparse
import os
import plistlib
import subprocess
import tempfile
import uuid
from pathlib import Path

OBJ = "￼"  # Shortcuts' placeholder character for an inline variable


def text(s: str) -> dict:
    return {"Value": {"string": s}, "WFSerializationType": "WFTextTokenString"}


def input_var(prop: str | None = None) -> dict:
    """Shortcut Input (the message), or one property of it, as an inline text token."""
    att = {"Type": "ExtensionInput"}
    if prop:
        att["Aggrandizements"] = [{"Type": "WFPropertyVariableAggrandizement", "PropertyName": prop}]
    return {"Value": {"string": OBJ, "attachmentsByRange": {"{0, 1}": att}}, "WFSerializationType": "WFTextTokenString"}


def fields(pairs: list[tuple[str, dict]]) -> dict:
    items = [{"WFItemType": 0, "WFKey": text(k), "WFValue": v} for k, v in pairs]
    return {"Value": {"WFDictionaryFieldValueItems": items}, "WFSerializationType": "WFDictionaryFieldValue"}


def comment(s: str) -> dict:
    return {"WFWorkflowActionIdentifier": "is.workflow.actions.comment", "WFWorkflowActionParameters": {"WFCommentActionText": s}}


def build(url: str, key: str) -> dict:
    # The sender arrives as a phone number. Look up its contact name so Duet can say who is waiting.
    name_uuid = str(uuid.uuid4()).upper()
    sender_as_input = {"Value": {"Type": "ExtensionInput",
                                 "Aggrandizements": [{"Type": "WFPropertyVariableAggrandizement", "PropertyName": "Sender"}]},
                       "WFSerializationType": "WFTextTokenAttachment"}
    get_name = {
        "WFWorkflowActionIdentifier": "is.workflow.actions.properties.contacts",
        "WFWorkflowActionParameters": {"UUID": name_uuid, "WFInput": sender_as_input, "WFContentItemPropertyName": "Name"},
    }
    name_out = {"Value": {"string": OBJ, "attachmentsByRange": {"{0, 1}": {
        "Type": "ActionOutput", "OutputUUID": name_uuid, "OutputName": "Name"}}}, "WFSerializationType": "WFTextTokenString"}
    post = {
        "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
        "WFWorkflowActionParameters": {
            "UUID": str(uuid.uuid4()).upper(),
            "WFURL": url,
            "WFHTTPMethod": "POST",
            "WFHTTPBodyType": "JSON",
            "ShowHeaders": True,
            "WFHTTPHeaders": fields([("Authorization", text(f"Bearer {key}"))]),
            # The whole input as text is the message body. "Sender" gives the number (proven 2026-12-15).
            "WFJSONValues": fields([("text", input_var()), ("sender", input_var("Sender")), ("sender_name", name_out), ("via", text("iphone-shortcut"))]),
        },
    }
    return {
        "WFWorkflowClientVersion": "3000",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 463140863, "WFWorkflowIconGlyphNumber": 59511},
        "WFWorkflowImportQuestions": [],
        "WFWorkflowTypes": [],
        "WFWorkflowInputContentItemClasses": ["WFStringContentItem", "WFGenericFileContentItem", "WFContactContentItem"],
        "WFWorkflowHasShortcutInputVariables": True,
        "WFWorkflowActions": [
            comment("Relay text to Duet: your Message automation runs this for each incoming text. "
                    "It sends the text and its sender to Duet Bridge, so Duet can list texts that wait for a reply."),
            comment("It never sends a text and reads nothing back. The key below opens only the text door. Never share this shortcut."),
            get_name,
            post,
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="the Worker URL plus /phone/text")
    ap.add_argument("--out", default=str(Path.home() / "duet-text-relay/Relay text to Duet.shortcut"))
    ap.add_argument("--unsigned", action="store_true", help="write the plain plist only (for checks)")
    a = ap.parse_args()
    key = (Path.home() / ".duet-bridge-lite-phone-token").read_text().strip()
    assert len(key) >= 32, "phone key file is missing or short"
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = plistlib.dumps(build(a.url, key), fmt=plistlib.FMT_BINARY)
    if a.unsigned:
        out.write_bytes(data)
    else:
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "relay.shortcut"
            raw.write_bytes(data)
            subprocess.run(["shortcuts", "sign", "--mode", "anyone", "--input", str(raw), "--output", str(out)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    os.chmod(out, 0o600)
    print(f"✔ wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
