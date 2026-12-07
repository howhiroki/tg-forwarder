#!/usr/bin/env python3
"""Telegram -> Discord forwarder (user-account watcher).

Logs in as the user's OWN Telegram account with Telethon (MTProto user
client), watches the public channels the user is subscribed to, and
forwards each new message to a Discord webhook with @everyone, as fast
as Telethon delivers the event (typically 1-5s).

Channels live in channels.txt (one per line, @username or -100... id).
The forwarder re-reads it every 60s: add a channel with `tadd @channel`
and it starts watching within a minute, no restart. config.json
"channels" is only the seed list used when channels.txt doesn't exist.

This is NOT a bot: the user does not own the channels, so no bot can be
added as admin. A user client reads any channel the account is a member of.

Config: config.json in this directory (chmod 600, secrets live there only).
Session: <session_name>.session in this directory (chmod 600, created on
first login, reused afterwards).
State: state.json in this directory (last forwarded message id, per channel).

Usage:
  ./venv/bin/python forward.py                 # run live (first run: interactive login)
  ./venv/bin/python forward.py --dry-run       # validate config, print sample payloads, no network
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import urllib.request
import urllib.error
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
CHANNELS_TXT = os.path.join(BASE_DIR, "channels.txt")
DEFAULT_STATE = os.path.join(BASE_DIR, "state.json")
RELOAD_INTERVAL = 60  # re-read channels.txt this often (seconds)

# Known channels: id -> (username, display name). Display name is what
# shows in the Discord embed author/title; the post link uses the username.
CHANNELS = {
    -1002584459162: ("JieunTopBlast", "Jieun's Top Blasting"),
    -1001685334248: ("og_moves", "OG Moves"),
}
CHANNEL_USERNAME = "JieunTopBlast"
CHANNEL_ID = -1002584459162
DISCORD_MAX_LEN = 2000
EMBED_COLOR = 0x2ECC71  # green left border, like the X Watcher cards
EMBED_DESC_MAX = 4096  # Discord embed description limit
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024  # Discord webhook file limit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(BASE_DIR, "forward.log")),
    ],
)
log = logging.getLogger("tg-forwarder")


def load_config(path=None):
    """Load config.json. Returns dict; raises a clear error if missing/bad."""
    if path is None:
        path = CONFIG_PATH
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"config not found: {path}\n"
            "Copy config.example.json to config.json and fill in your values."
        )
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg


def resolve_channel(entry):
    """Resolve one config channel entry to a channel dict.

    Entry is a channel id (int, e.g. -1002584459162) or a @username (str).
    Returns {"id": int|None, "username": str, "title": str}. Unknown ids
    get a title derived from the username (or the id itself).
    """
    if isinstance(entry, int):
        username, title = CHANNELS.get(entry, (str(entry), str(entry)))
        return {"id": entry, "username": username, "title": title}
    username = str(entry).lstrip("@")
    for cid, (uname, title) in CHANNELS.items():
        if uname.lower() == username.lower():
            return {"id": cid, "username": uname, "title": title}
    return {"id": None, "username": username, "title": username}


def channel_key(entry):
    """Canonical key for one channel entry, for dedupe/diffing.

    Int ids key by id; usernames key by lowercase name without @.
    """
    if isinstance(entry, int):
        return ("id", entry)
    return ("user", str(entry).lstrip("@").lower())


def parse_channels_text(text):
    """Parse channels.txt content.

    One channel per line: @username or -100... id. Blank lines and lines
    starting with # are ignored. Returns (entries, skipped): entries are
    ints (ids) or username strings, deduped in first-seen order; skipped
    is a list of lines that didn't look like a channel at all.
    """
    import re

    entries = []
    seen = set()
    skipped = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.fullmatch(r"-?\d+", line):
            entry = int(line)
        elif re.fullmatch(r"@?[A-Za-z0-9_]{5,64}", line):
            entry = line.lstrip("@")
        else:
            skipped.append(line)
            continue
        key = channel_key(entry)
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries, skipped


def load_channels_file(path=None):
    """Read channels.txt. Returns (entries, skipped), or None if no file."""
    if path is None:
        path = CHANNELS_TXT
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return parse_channels_text(f.read())


def entry_identity(entry):
    """Identity of one channel entry, for diffing the watch set.

    Known channels (JieunTopBlast, og_moves) identify by their id no
    matter whether the entry is the id or the @username, so switching
    forms never looks like a remove+add. Unknown names identify by
    lowercase username until they resolve.
    """
    ch = resolve_channel(entry)
    if ch["id"] is not None:
        return ("id", ch["id"])
    return ("user", ch["username"].lower())


def diff_channel_entries(current_keys, entries):
    """Pure diff for the reload loop.

    current_keys: set of entry_identity() for channels currently watched.
    entries: parsed channels.txt entries.
    Returns (added_entries, removed_keys): entries to start watching
    (in file order, first-seen only) and keys to stop watching.
    """
    new_keys = {entry_identity(e) for e in entries}
    added = [e for e in entries if entry_identity(e) not in current_keys]
    removed = [k for k in current_keys if k not in new_keys]
    return added, removed


def get_channels(cfg):
    """Channels to watch.

    channels.txt is the live source of truth when it exists; otherwise
    falls back to config "channels" (list of ids and/or @usernames), then
    to the single legacy "channel" value.
    """
    loaded = load_channels_file()
    if loaded is not None:
        return [resolve_channel(e) for e in loaded[0]]
    entries = cfg.get("channels")
    if entries:
        return [resolve_channel(e) for e in entries]
    return [resolve_channel(cfg.get("channel", CHANNEL_ID))]


def channels_source(cfg):
    """Where the channel list came from, for logging/dry-run."""
    if os.path.exists(CHANNELS_TXT):
        return "channels.txt"
    if cfg.get("channels"):
        return 'config "channels"'
    return 'config "channel"'


def validate_config(cfg):
    """Check config shape. Returns a list of problems (empty = valid)."""
    problems = []
    api_id = cfg.get("api_id")
    if not isinstance(api_id, int) or api_id <= 0:
        problems.append("api_id must be a positive integer from my.telegram.org")
    api_hash = cfg.get("api_hash")
    if not isinstance(api_hash, str) or not api_hash or "YOUR_" in api_hash:
        problems.append("api_hash is missing or still a placeholder")
    phone = cfg.get("phone")
    if not isinstance(phone, str) or not phone or "YOUR_" in phone:
        problems.append("phone is missing or still a placeholder (e.g. +234...)")
    webhook = cfg.get("discord_webhook_url")
    if not isinstance(webhook, str) or not webhook.startswith(
        "https://discord.com/api/webhooks/"
    ):
        problems.append(
            "discord_webhook_url must be a Discord webhook URL "
            "(https://discord.com/api/webhooks/...)"
        )
    entries = cfg.get("channels")
    if entries is not None:
        if not isinstance(entries, list) or not entries:
            problems.append('"channels" must be a non-empty list of channel ids or @usernames')
        else:
            for e in entries:
                if not isinstance(e, (int, str)) or not e:
                    problems.append(
                        'each "channels" entry must be a channel id '
                        "(e.g. -1002584459162) or @username"
                    )
    else:
        channel = cfg.get("channel", CHANNEL_ID)
        if not isinstance(channel, (int, str)) or not channel:
            problems.append("channel must be a channel id (e.g. -1002584459162) or @username")
    return problems


def load_state(path):
    """Load state. Format: {"last_seen": {"<channel_id>": <msg_id>, ...}}.

    Migrates the old single-channel format {"last_seen_id": N}, which
    belonged to @JieunTopBlast, into the per-channel dict.
    """
    state = {"last_seen": {}}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (json.JSONDecodeError, OSError):
            log.warning("state file unreadable, starting fresh: %s", path)
            return state
        if isinstance(raw, dict):
            if isinstance(raw.get("last_seen"), dict):
                state["last_seen"] = {
                    str(k): int(v) for k, v in raw["last_seen"].items()
                }
            elif isinstance(raw.get("last_seen_id"), int):
                state["last_seen"] = {str(CHANNEL_ID): raw["last_seen_id"]}
    return state


def last_seen_for(state, channel_id):
    return state.get("last_seen", {}).get(str(channel_id), 0)


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def build_discord_payload(message, channel=None, attachment_name=None, media_too_large=False):
    """Build the Discord webhook payload for one Telegram message.

    `message` is a dict with: id, text, media_type (or None), forwarded_from
    (or None), date (ISO string or None), views (or None). `channel` is the
    channel dict from resolve_channel() (defaults to @JieunTopBlast) — the
    embed author, title and post link use the message's actual source
    channel. Returns {"content": "@everyone", "embeds": [...]} — an X
    Watcher-style card with the channel as author, a clickable title, the
    text, the view count, and the attached photo shown in the card when
    attachment_name is given (the file itself is uploaded alongside, see
    post_to_discord).
    """
    if channel is None:
        channel = resolve_channel(CHANNEL_ID)
    msg_id = message["id"]
    text = (message.get("text") or "").strip()
    forwarded_from = message.get("forwarded_from")
    link = "https://t.me/{username}/{message_id}".format(
        username=channel["username"], message_id=msg_id
    )

    desc_lines = []
    if forwarded_from:
        desc_lines.append(f"Forwarded from {forwarded_from}:")
    if text:
        desc_lines.append(text)
    elif message.get("media_type"):
        desc_lines.append(f"[{message['media_type']} - no text]")
    else:
        desc_lines.append("[message with no text]")
    if media_too_large:
        desc_lines.append("\n[media too large to attach - open the link to view it]")
    description = "\n".join(desc_lines)
    if len(description) > EMBED_DESC_MAX:
        description = description[: EMBED_DESC_MAX - 12] + "\n(truncated)"

    embed = {
        "author": {"name": channel["title"]},
        "title": "New post — @{username}".format(username=channel["username"]),
        "url": link,
        "description": description,
        "color": EMBED_COLOR,
        "footer": {"text": "Telegram"},
    }
    if message.get("date"):
        embed["timestamp"] = message["date"]
    if message.get("views") is not None:
        embed["fields"] = [
            {"name": "Views", "value": str(message["views"]), "inline": True}
        ]
    if attachment_name:
        embed["image"] = {"url": f"attachment://{attachment_name}"}
    return {"content": "@everyone", "embeds": [embed]}


def build_multipart_body(payload, file_bytes, filename, mime):
    """Build a multipart/form-data body for a webhook file upload.

    Returns (body_bytes, content_type). Discord expects the JSON in a
    `payload_json` field and the file in `files[0]`; the embed refers to
    the file as attachment://<filename>.
    """
    boundary = "----tgfwd" + uuid.uuid4().hex
    body = bytearray()

    def add_field(name, value, fname=None, ctype=None):
        body.extend(f"--{boundary}\r\n".encode())
        disp = f'Content-Disposition: form-data; name="{name}"'
        if fname:
            disp += f'; filename="{fname}"'
        body.extend(disp.encode() + b"\r\n")
        if ctype:
            body.extend(f"Content-Type: {ctype}\r\n".encode())
        body.extend(b"\r\n")
        if isinstance(value, str):
            body.extend(value.encode("utf-8"))
        else:
            body.extend(value)
        body.extend(b"\r\n")

    add_field("payload_json", json.dumps(payload))
    add_field("files[0]", file_bytes, fname=filename, ctype=mime)
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def post_to_discord(webhook_url, payload, attachment=None, timeout=15):
    """POST one payload to the Discord webhook (blocking; call in executor).

    `attachment` is None or (file_bytes, filename, mime_type): when given,
    the payload goes as multipart/form-data with the file attached.
    Returns (ok, status). Retries once after a 429 using Retry-After.
    """
    if attachment is not None:
        data, content_type = build_multipart_body(payload, *attachment)
    else:
        data = json.dumps(payload).encode("utf-8")
        content_type = "application/json"
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={
            "Content-Type": content_type,
            "User-Agent": "tg-forwarder/1.0",
        },
        method="POST",
    )

    def _once():
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, resp.status

    try:
        return _once()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry_after = 1.0
            try:
                retry_after = float(e.headers.get("Retry-After", "1"))
            except ValueError:
                pass
            log.warning("Discord 429, retrying after %.1fs", retry_after)
            import time

            time.sleep(min(retry_after, 10))
            try:
                return _once()
            except urllib.error.HTTPError as e2:
                return False, e2.code
            except Exception as e2:  # noqa: BLE001 - report and move on
                log.error("Discord retry failed: %s", e2)
                return False, 0
        log.error("Discord webhook HTTP %s", e.code)
        return False, e.code
    except Exception as e:  # noqa: BLE001 - report and move on
        log.error("Discord webhook failed: %s", e)
        return False, 0


def describe_message(msg):
    """Turn a Telethon Message into the plain dict build_discord_payload needs."""
    text = msg.message or ""
    media_type = None
    media_size = None
    media_name = None
    media_mime = None
    if msg.media:
        cls = type(msg.media).__name__.replace("MessageMedia", "").lower()
        if cls == "photo":
            media_type = "photo"
            try:
                sizes = msg.media.photo.sizes
                media_size = max(
                    (s.size for s in sizes if hasattr(s, "size")), default=None
                )
            except Exception:  # noqa: BLE001 - size is best-effort
                media_size = None
            media_name = "image.jpg"
            media_mime = "image/jpeg"
        elif cls == "document":
            doc = msg.media.document
            media_size = getattr(doc, "size", None)
            media_mime = getattr(doc, "mime_type", None) or "application/octet-stream"
            for attr in getattr(doc, "attributes", []):
                if getattr(attr, "file_name", None):
                    media_name = attr.file_name
                    break
            if not media_name:
                ext = {
                    "video/mp4": "video.mp4",
                    "image/png": "image.png",
                    "image/jpeg": "image.jpg",
                    "image/gif": "image.gif",
                    "image/webp": "image.webp",
                }.get(media_mime, "file.bin")
                media_name = ext
            if media_mime.startswith("image/"):
                media_type = "photo"
            elif media_mime.startswith("video/"):
                media_type = "video"
            else:
                media_type = "document"
        elif cls == "webpage":
            media_type = None  # link preview only, text carries it
        else:
            media_type = cls or "media"
    forwarded_from = None
    if getattr(msg, "fwd_from", None):
        fwd = msg.fwd_from
        if getattr(fwd, "from_name", None):
            forwarded_from = fwd.from_name
        elif getattr(fwd, "from_id", None):
            forwarded_from = f"channel {fwd.from_id}"
    date = None
    if getattr(msg, "date", None):
        try:
            date = msg.date.isoformat()
        except Exception:  # noqa: BLE001 - timestamp is best-effort
            date = None
    return {
        "id": msg.id,
        "text": text,
        "media_type": media_type,
        "forwarded_from": forwarded_from,
        "date": date,
        "views": getattr(msg, "views", None),
        "media_size": media_size,
        "media_name": media_name,
        "media_mime": media_mime,
    }


async def forward_one(loop, webhook_url, message_dict, channel, attachment=None, media_too_large=False):
    """Build the embed payload (with the attached photo shown in the card
    when the attachment is an image) and POST it to Discord."""
    attach_name = None
    if attachment and message_dict.get("media_type") == "photo":
        attach_name = attachment[1]
    payload = build_discord_payload(
        message_dict,
        channel,
        attachment_name=attach_name,
        media_too_large=media_too_large,
    )
    ok, status = await loop.run_in_executor(
        None, post_to_discord, webhook_url, payload, attachment
    )
    if ok:
        log.info(
            "forwarded msg %s to Discord (HTTP %s)",
            message_dict["id"],
            status,
        )
    else:
        log.error(
            "FAILED to forward msg %s to Discord (status %s)",
            message_dict["id"],
            status,
        )
    return ok


async def main_async(cfg):
    from telethon import TelegramClient, events
    from telethon.errors import UserNotParticipantError
    from telethon.tl.functions.channels import GetParticipantRequest

    session_path = os.path.join(BASE_DIR, cfg.get("session_name", "tg_session"))
    state_path = cfg.get("state_file") or DEFAULT_STATE
    state = load_state(state_path)
    webhook_url = cfg["discord_webhook_url"]

    client = TelegramClient(
        session_path,
        cfg["api_id"],
        cfg["api_hash"],
    )

    # First run: interactive login. Telethon prompts for the phone code
    # (and 2FA password if set) on stdin, then saves the session file.
    await client.start(phone=cfg.get("phone"))
    try:
        os.chmod(session_path + ".session", 0o600)
    except OSError:
        pass

    me = await client.get_me()
    log.info("logged in as %s (id %s)", getattr(me, "username", None), me.id)

    # A fresh session has no cached access_hash for a channel id, so
    # get_entity(id) fails with "Could not find the input entity". Loading
    # the account's dialogs first populates the cache (the account is a
    # member of the channel); fall back to the public username if needed.
    await client.get_dialogs()

    # Live watch set. watched: channel id -> channel dict (from
    # resolve_channel, with real id/title filled in). watched_keys maps a
    # channels.txt entry key to the channel id it resolved to, so the
    # reload loop can tell added from removed. warned: entry keys we
    # already logged a not-a-member warning for (retried silently).
    watched = {}
    entities = {}
    watched_keys = {}
    warned = set()
    loop = asyncio.get_running_loop()

    async def is_member(entity):
        """True if the account is a member of this channel entity."""
        try:
            await client(GetParticipantRequest(channel=entity, participant="me"))
            return True
        except (UserNotParticipantError, ValueError):
            return False

    async def watch_channel(entry):
        """Start watching one channels.txt/config entry.

        Returns the entity, or None if it can't be watched right now
        (not a member, bad name). A failure only logs a warning — the
        other channels keep working, and the reload loop retries it
        every minute, so joining the channel later picks it up with no
        restart. A brand-new channel gets its baseline set to the latest
        message (no history dump); a channel watched before catches up
        on messages posted while it was away.
        """
        key = entry_identity(entry)
        ch = resolve_channel(entry)
        lookup = ch["id"] if ch["id"] is not None else ch["username"]
        try:
            entity = await client.get_entity(lookup)
        except ValueError:
            try:
                entity = await client.get_entity(ch["username"])
            except ValueError:
                if key not in warned:
                    warned.add(key)
                    log.warning(
                        "cannot find channel %s — check the name/id in "
                        "channels.txt, skipping for now",
                        entry,
                    )
                return None
        if entity.id in watched:
            watched_keys[key] = entity.id
            return entity
        if not await is_member(entity):
            if key not in warned:
                warned.add(key)
                log.warning(
                    "not a member of @%s — join it first: https://t.me/%s — "
                    "skipping for now, will retry",
                    ch["username"],
                    ch["username"],
                )
            return None
        warned.discard(key)
        entities[entity.id] = entity
        ch["id"] = entity.id
        ch["title"] = getattr(entity, "title", None) or ch["title"]
        watched[entity.id] = ch
        watched_keys[key] = entity.id
        log.info("watching channel: %s (id %s)", ch["title"], entity.id)

        # Baseline / catch-up, per channel.
        first_run = last_seen_for(state, entity.id) == 0
        recent = await client.get_messages(entity, limit=20)
        if first_run:
            if recent:
                state.setdefault("last_seen", {})[str(entity.id)] = recent[0].id
                save_state(state_path, state)
                log.info(
                    "first run for %s: baseline set to msg %s, no backfill",
                    getattr(entity, "title", entity.id),
                    recent[0].id,
                )
        else:
            missed = [
                m for m in reversed(recent)
                if m.id > last_seen_for(state, entity.id)
            ]
            if missed:
                log.info(
                    "catching up on %d missed message(s) in %s",
                    len(missed),
                    getattr(entity, "title", entity.id),
                )
                for m in missed:
                    await handle(m, entity.id)
        return entity

    async def handle(msg, chat_id):
        ch = watched.get(chat_id)
        if ch is None:
            return
        msg_dict = describe_message(msg)
        if msg_dict["id"] <= last_seen_for(state, chat_id):
            return  # already forwarded (restart / duplicate delivery)
        attachment = None
        media_too_large = False
        if msg_dict.get("media_type") in ("photo", "video", "document"):
            size = msg_dict.get("media_size")
            if size is not None and size > MAX_ATTACHMENT_BYTES:
                media_too_large = True
            else:
                try:
                    data = await client.download_media(msg, file=bytes)
                    if data:
                        attachment = (
                            data,
                            msg_dict.get("media_name") or "file.bin",
                            msg_dict.get("media_mime")
                            or "application/octet-stream",
                        )
                except Exception as e:  # noqa: BLE001 - text still forwards
                    log.warning(
                        "media download failed for msg %s: %s", msg_dict["id"], e
                    )
        ok = await forward_one(
            loop,
            webhook_url,
            msg_dict,
            ch,
            attachment=attachment,
            media_too_large=media_too_large,
        )
        if ok:
            state.setdefault("last_seen", {})[str(chat_id)] = msg_dict["id"]
            save_state(state_path, state)

    async def sync_channels():
        """Re-read the channel list and apply adds/removes, no restart.

        channels.txt is the source of truth when it exists, else config.
        Added channels go through watch_channel (baseline, no history
        dump); removed ones stop being watched.
        """
        loaded = load_channels_file()
        if loaded is not None:
            entries, skipped = loaded
            source = "channels.txt"
        else:
            entries = cfg.get("channels") or [cfg.get("channel", CHANNEL_ID)]
            skipped = []
            source = "config"
        if skipped:
            log.warning(
                "%s: skipped %d line(s) that are not a channel: %s",
                source,
                len(skipped),
                ", ".join(skipped),
            )
        added, removed = diff_channel_entries(set(watched_keys), entries)
        for key in removed:
            cid = watched_keys.pop(key)
            if cid in watched_keys.values():
                continue  # still listed under another form (id vs @name)
            title = watched.get(cid, {}).get("title", cid)
            watched.pop(cid, None)
            entities.pop(cid, None)
            warned.discard(key)
            log.info("stopped watching %s (removed from %s)", title, source)
        for entry in added:
            await watch_channel(entry)

    async def reload_loop():
        while True:
            await asyncio.sleep(RELOAD_INTERVAL)
            try:
                await sync_channels()
            except Exception as e:  # noqa: BLE001 - reload must never kill the forwarder
                log.warning("channels reload failed: %s", e)

    # Startup: watch the seed list (channels.txt if present, else config).
    log.info("channel list source: %s", channels_source(cfg))
    for ch in get_channels(cfg):
        await watch_channel(ch["id"] if ch["id"] is not None else ch["username"])
    if not watched:
        log.warning(
            "watching NO channels right now — add one with: tadd @channel "
            "(it will be picked up within %ds, no restart)",
            RELOAD_INTERVAL,
        )

    # The handler is deliberately unfiltered: the watch set changes at
    # runtime, so it checks membership in `watched` itself.
    @client.on(events.NewMessage())
    async def on_new_message(event):
        if event.chat_id not in watched:
            return
        await handle(event.message, event.chat_id)

    asyncio.create_task(reload_loop())
    log.info("listening for new messages...")
    await client.run_until_disconnected()
    return 0


def dry_run():
    """Validate config and show sample payloads. No network at all."""
    print("=== tg-forwarder dry run (no Telegram, no Discord) ===\n")
    try:
        cfg = load_config()
    except FileNotFoundError as e:
        print(str(e))
        print("\nCreate it from config.example.json first.")
        return 1
    problems = validate_config(cfg)
    print("config file:", CONFIG_PATH)
    if problems:
        print("config status: INVALID - fix these:")
        for p in problems:
            print("  -", p)
    else:
        print("config status: VALID")
        print("  api_id: <set>")
        print("  api_hash: <set>")
        print("  phone: <set>")
        print(f"  channels (from {channels_source(cfg)}):")
        for ch in get_channels(cfg):
            print(f"    - @{ch['username']} (id {ch['id']})")
        print("  session:", cfg.get("session_name", "tg_session"))
    print("\n--- sample payloads (what WOULD be posted) ---\n")
    samples = [
        {
            "id": 1234,
            "text": "Jieun call: $PEPE breaking out, NFA DYOR",
            "media_type": None,
            "forwarded_from": None,
            "date": "2026-11-07T20:55:42+00:00",
            "views": 128,
            "media_size": None,
            "media_name": None,
            "media_mime": None,
        },
        {
            "id": 1235,
            "text": "New NFT mint live on OpenSea",
            "media_type": "photo",
            "forwarded_from": None,
            "date": "2026-11-07T20:56:10+00:00",
            "views": 42,
            "media_size": 182400,
            "media_name": "image.jpg",
            "media_mime": "image/jpeg",
        },
        {
            "id": 1236,
            "text": "Check this out",
            "media_type": None,
            "forwarded_from": "Some Other Channel",
            "date": "2026-11-07T20:57:00+00:00",
            "views": 7,
            "media_size": None,
            "media_name": None,
            "media_mime": None,
        },
        {
            "id": 1237,
            "text": "",
            "media_type": "photo",
            "forwarded_from": None,
            "date": "2026-11-07T20:58:00+00:00",
            "views": None,
            "media_size": 96400,
            "media_name": "image.jpg",
            "media_mime": "image/jpeg",
        },
    ]
    for s, ch in zip(samples, [resolve_channel(CHANNEL_ID), resolve_channel(CHANNEL_ID), resolve_channel(-1001685334248), resolve_channel(-1001685334248)]):
        # The photo samples would upload the image alongside; dry-run shows
        # the payload as it would look with the image attached.
        attach = "image.jpg" if s["media_type"] == "photo" else None
        print(json.dumps(build_discord_payload(s, ch, attachment_name=attach), indent=2))
        print()
    return 0 if not problems else 1


def main():
    global CONFIG_PATH
    parser = argparse.ArgumentParser(description="Telegram -> Discord forwarder")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate config and print sample payloads without connecting",
    )
    parser.add_argument(
        "--config",
        default=CONFIG_PATH,
        help="path to config.json (default: ./config.json)",
    )
    args = parser.parse_args()

    CONFIG_PATH = args.config

    if args.dry_run:
        return dry_run()

    try:
        cfg = load_config(CONFIG_PATH)
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        return 1
    problems = validate_config(cfg)
    if problems:
        print("config invalid:", file=sys.stderr)
        for p in problems:
            print("  -", p, file=sys.stderr)
        return 1
    if os.path.exists(CONFIG_PATH):
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    try:
        return asyncio.run(main_async(cfg))
    except KeyboardInterrupt:
        log.info("stopped by user")
    return 0


if __name__ == "__main__":
    sys.exit(main())
