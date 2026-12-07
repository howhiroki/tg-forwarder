#!/usr/bin/env python3
"""Tests for channels.txt live-reload + tadd. No network, no secrets.

Run: ./venv/bin/python test_channels.py
Covers: parsing, diffing, config fallback, tadd behaviour, and the real
reload loop (fake Telethon client) — add/remove/retry a channel mid-run.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import forward  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


# --- pure parsing -----------------------------------------------------------
print("== parse_channels_text ==")
entries, skipped = forward.parse_channels_text(
    "# comment\n\n@JieunTopBlast\n-1001685334248\nog_moves\n"
    "@OG_MOVES\nnot a channel!!\n-1001685334248\n"
)
check("parses ids and usernames", entries == ["JieunTopBlast", -1001685334248, "og_moves"], repr(entries))
check("dedupes case/@ variants", len(entries) == 3, repr(entries))
check("skips invalid lines", skipped == ["not a channel!!"], repr(skipped))
entries, skipped = forward.parse_channels_text("")
check("empty file -> empty", entries == [] and skipped == [])
entries, _ = forward.parse_channels_text("   \n# only comments\n")
check("comments-only -> empty", entries == [])

print("== diff_channel_entries ==")
added, removed = forward.diff_channel_entries(
    {("id", -1002584459162)},
    ["JieunTopBlast", "og_moves"],
)
check("add only (id form == @name form)", added == ["og_moves"] and removed == [], repr((added, removed)))
added, removed = forward.diff_channel_entries(
    {("id", -1002584459162), ("id", -1001685334248)},
    ["og_moves"],
)
check("remove only", added == [] and removed == [("id", -1002584459162)], repr((added, removed)))
added, removed = forward.diff_channel_entries(set(), [])
check("empty -> empty", added == [] and removed == [])
check("unknown name keys by username",
      forward.entry_identity("SomeChannel") == ("user", "somechannel"))

print("== get_channels precedence ==")
with tempfile.TemporaryDirectory() as d:
    old_txt = forward.CHANNELS_TXT
    forward.CHANNELS_TXT = os.path.join(d, "channels.txt")
    try:
        cfg = {"channels": [-1002584459162], "channel": -1002584459162}
        check("config fallback (no file)", [c["id"] for c in forward.get_channels(cfg)] == [-1002584459162])
        with open(forward.CHANNELS_TXT, "w") as f:
            f.write("@og_moves\n")
        check("file wins over config", [c["username"] for c in forward.get_channels(cfg)] == ["og_moves"])
        os.remove(forward.CHANNELS_TXT)
        check("legacy single channel", [c["id"] for c in forward.get_channels({"channel": -1001685334248})] == [-1001685334248])
    finally:
        forward.CHANNELS_TXT = old_txt

print("== state baseline helpers ==")
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "state.json")
    check("fresh state empty", forward.load_state(p) == {"last_seen": {}})
    with open(p, "w") as f:
        json.dump({"last_seen_id": 42}, f)
    check("legacy state migrates to Jieun", forward.load_state(p) == {"last_seen": {"-1002584459162": 42}})
    check("last_seen_for", forward.last_seen_for(forward.load_state(p), -1002584459162) == 42)


# --- fake Telethon for the live-reload end-to-end test -----------------------
print("== live reload loop (fake Telegram) ==")


class FakeUserNotParticipantError(Exception):
    pass


class FakeGetParticipantRequest:
    def __init__(self, channel, participant):
        self.channel = channel
        self.participant = participant


class FakeEntity:
    def __init__(self, cid, username, title):
        self.id = cid
        self.username = username
        self.title = title


class FakeMessage:
    def __init__(self, mid, text="hi"):
        self.id = mid
        self.message = text
        self.media = None
        self.fwd_from = None
        self.date = None
        self.views = None


class FakeClient:
    """Minimal Telethon stand-in. members: class-level set of channel ids
    the account has joined (so the test can 'join' mid-run)."""

    members = {-1002584459162, -1001685334248}

    ENTITIES = {
        -1002584459162: FakeEntity(-1002584459162, "JieunTopBlast", "Jieun's Top Blasting"),
        -1001685334248: FakeEntity(-1001685334248, "og_moves", "OG Moves"),
        -1009999999999: FakeEntity(-1009999999999, "notjoined", "Not Joined"),
    }
    BY_NAME = {e.username.lower(): e for e in ENTITIES.values()}

    def __init__(self, session, api_id, api_hash):
        self.get_entity_calls = []
        self.latest = {cid: 5000 for cid in self.ENTITIES}

    async def start(self, phone=None):
        return None

    async def get_me(self):
        return FakeEntity(999, "me", "Me")

    async def get_dialogs(self):
        return []

    async def get_entity(self, lookup):
        self.get_entity_calls.append(lookup)
        if isinstance(lookup, int):
            ent = self.ENTITIES.get(lookup)
        else:
            ent = self.BY_NAME.get(str(lookup).lower())
        if ent is None:
            raise ValueError("Could not find the input entity")
        return ent

    async def __call__(self, req):
        if isinstance(req, FakeGetParticipantRequest):
            if req.channel.id not in self.members:
                raise FakeUserNotParticipantError("not a participant")
            return True
        raise NotImplementedError(req)

    async def get_messages(self, entity, limit=20):
        return [FakeMessage(self.latest[entity.id], "latest post")]

    async def download_media(self, msg, file=None):
        return None

    def on(self, event):
        def deco(fn):
            return fn
        return deco

    async def run_until_disconnected(self):
        await asyncio.sleep(3600)


def install_fake_telethon():
    telethon = types.ModuleType("telethon")
    telethon.TelegramClient = FakeClient
    events_mod = types.ModuleType("telethon.events")

    def NewMessage(*a, **k):
        return object()

    events_mod.NewMessage = NewMessage
    telethon.events = events_mod
    errors_mod = types.ModuleType("telethon.errors")
    errors_mod.UserNotParticipantError = FakeUserNotParticipantError
    tl_mod = types.ModuleType("telethon.tl")
    funcs_mod = types.ModuleType("telethon.tl.functions")
    channels_mod = types.ModuleType("telethon.tl.functions.channels")
    channels_mod.GetParticipantRequest = FakeGetParticipantRequest
    sys.modules["telethon"] = telethon
    sys.modules["telethon.events"] = events_mod
    sys.modules["telethon.errors"] = errors_mod
    sys.modules["telethon.tl"] = tl_mod
    sys.modules["telethon.tl.functions"] = funcs_mod
    sys.modules["telethon.tl.functions.channels"] = channels_mod


async def e2e():
    install_fake_telethon()
    logs = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    forward.log.addHandler(ListHandler())
    forward.log.setLevel(logging.INFO)
    forward.RELOAD_INTERVAL = 0.05

    with tempfile.TemporaryDirectory() as d:
        forward.BASE_DIR = d
        forward.CHANNELS_TXT = os.path.join(d, "channels.txt")
        forward.DEFAULT_STATE = os.path.join(d, "state.json")
        cfg = {
            "api_id": 123,
            "api_hash": "hash",
            "phone": "+234000000000",
            "discord_webhook_url": "http://127.0.0.1:9/hook",
            "channels": [-1002584459162],
            "session_name": "tg_session",
            "state_file": "",
        }
        with open(forward.CHANNELS_TXT, "w") as f:
            f.write("@JieunTopBlast\n")

        task = asyncio.create_task(forward.main_async(cfg))
        await asyncio.sleep(0.3)
        check("startup watches Jieun", any("watching channel: Jieun's Top Blasting" in m for m in logs), repr(logs[-5:]))
        check("baseline set, no backfill", any("baseline set to msg 5000" in m for m in logs))

        # add og_moves mid-run -> picked up without restart
        with open(forward.CHANNELS_TXT, "a") as f:
            f.write("@og_moves\n")
        await asyncio.sleep(0.3)
        check("reload picks up og_moves", any("watching channel: OG Moves" in m for m in logs), repr(logs[-5:]))

        # add a channel the account is NOT a member of -> warning, stays alive
        with open(forward.CHANNELS_TXT, "a") as f:
            f.write("@notjoined\n")
        await asyncio.sleep(0.3)
        check("not-a-member warns, no crash", any("not a member of @notjoined" in m for m in logs), repr(logs[-5:]))
        check("forwarder still running", not task.done())

        # join it later -> the reload retry picks it up automatically
        FakeClient.members = {-1002584459162, -1001685334248, -1009999999999}
        await asyncio.sleep(0.3)
        check("join-later retry picks it up", any("watching channel: Not Joined" in m for m in logs), repr(logs[-5:]))

        # remove og_moves mid-run -> stops watching within one reload
        with open(forward.CHANNELS_TXT, "w") as f:
            f.write("@JieunTopBlast\n@notjoined\n")
        await asyncio.sleep(0.3)
        check("removing a channel stops it", any("stopped watching OG Moves" in m for m in logs), repr(logs[-5:]))

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


asyncio.run(e2e())

# --- tadd -------------------------------------------------------------------
print("== tadd ==")
with tempfile.TemporaryDirectory() as d:
    tadd = os.path.join(HERE, "tadd")
    shutil_dir = d
    # run tadd from the temp dir by copying it there (it uses its own dir)
    import shutil
    shutil.copy(tadd, os.path.join(d, "tadd"))
    t = os.path.join(d, "tadd")

    def run(*args):
        return subprocess.run(["bash", t, *args], capture_output=True, text=True)

    r = run("@og_moves")
    check("tadd adds @username", r.returncode == 0 and "added @og_moves" in r.stdout, r.stdout + r.stderr)
    r = run("og_moves")
    check("tadd dedupes without @", "already watching" in r.stdout, r.stdout)
    r = run("OG_MOVES")
    check("tadd dedupes case-insensitively", "already watching" in r.stdout, r.stdout)
    r = run("-1001685334248")
    check("tadd adds id as separate entry", "added -1001685334248" in r.stdout, r.stdout)
    r = run("not a channel!!")
    check("tadd rejects garbage", r.returncode != 0, r.stdout + r.stderr)
    r = run("--list")
    check("tadd --list shows channels", "@og_moves" in r.stdout and "-1001685334248" in r.stdout, r.stdout)
    with open(os.path.join(d, "channels.txt")) as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    check("channels.txt content", lines == ["@og_moves", "-1001685334248"], repr(lines))

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
