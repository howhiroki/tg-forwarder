#!/usr/bin/env python3
"""Check the Telegram account is a member of every channel in config.json.

Run BEFORE restarting the forwarder after an upgrade. Uses the existing
Telethon session file (no login prompt, no code). Exits 0 if the account
is a member of all channels, 1 otherwise, printing a plain message that
names the channel to join. Never posts anything anywhere.
"""
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    cfg_path = os.path.join(BASE_DIR, "config.json")
    if not os.path.exists(cfg_path):
        print("ERROR: config.json not found in", BASE_DIR)
        return 1
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    entries = cfg.get("channels") or [cfg.get("channel", -1002584459162)]
    session_path = os.path.join(BASE_DIR, cfg.get("session_name", "tg_session"))

    from telethon import TelegramClient
    from telethon.errors import UserNotParticipantError
    from telethon.tl.functions.channels import GetParticipantRequest

    async def check():
        client = TelegramClient(session_path, cfg["api_id"], cfg["api_hash"])
        await client.connect()
        if not await client.is_user_authorized():
            print(
                "ERROR: Telegram session is not logged in. Run forward.py "
                "once interactively to log in, then try again."
            )
            return 1
        await client.get_dialogs()
        missing = []
        for entry in entries:
            try:
                entity = await client.get_entity(entry)
            except ValueError:
                entity = await client.get_entity(str(entry).lstrip("@"))
            username = getattr(entity, "username", None) or str(entry)
            try:
                await client(
                    GetParticipantRequest(channel=entity, participant="me")
                )
                print(f"MEMBER: @{username} (id {entity.id})")
            except UserNotParticipantError:
                print(
                    f"NOT A MEMBER: @{username} — join it first: "
                    f"https://t.me/{username}"
                )
                missing.append(username)
        await client.disconnect()
        if missing:
            print(
                "\nERROR: Telegram account is not a member of: "
                + ", ".join("@" + m for m in missing)
                + "\nJoin the channel(s) above in Telegram, then run the "
                "install again. Nothing was restarted."
            )
            return 1
        print("\nOK: account is a member of all configured channels.")
        return 0

    import asyncio

    return asyncio.run(check())


if __name__ == "__main__":
    sys.exit(main())
