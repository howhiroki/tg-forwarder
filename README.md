# Telegram → Discord forwarder

Watches the Telegram channels listed in `channels.txt` — currently
**@JieunTopBlast ("Jieun's Top Blasting")** and **@og_moves ("OG Moves")** —
and forwards each new message to a Discord webhook in **#telegram-alpha**,
tagged `@everyone`. Delivery is event-driven through Telethon, so a new
post normally lands in Discord within 1–5 seconds, like the user's
existing X watcher script.

## Adding a channel — just like the X Watcher's `xadd`

```sh
tadd @somechannel
```

That's it. The forwarder re-reads `channels.txt` every 60 seconds and
starts watching the new channel on its own — **no restart, no reinstall,
no editing files**. To stop watching one, delete its line from
`~/tg-forwarder/channels.txt` (or `tadd --list` to see what's watched).
The Telegram account must already be a member of the channel; if it
isn't, the forwarder logs a warning and picks the channel up by itself
once you join it. A newly added channel never dumps old history — it
starts from the latest message.

## Why a user account, not a bot

The user does **not** own this channel, they are only a subscriber, so no bot
can be added to it as an admin. A bot therefore cannot see the channel's
posts. This script logs in as the user's **own Telegram account** (MTProto
user client via Telethon) and reads the channel exactly like the Telegram app
does. Nothing is posted to Telegram; the account only reads.

## Files

- `forward.py` — the forwarder. Listens for new messages, posts them to Discord.
- `channels.txt` — the live channel list, one per line (`@username` or `-100...` id). This is the source of truth; the forwarder re-reads it every 60s.
- `tadd` — helper: `tadd @channel` adds a channel to `channels.txt` (dedupes, no editing needed). Installed on PATH as `tadd` by install.sh.
- `venv/` — Python virtualenv with Telethon 1.45.0 installed. Local test copy
  only; virtualenvs are **not portable**, so it is NOT part of the deploy
  package. The server builds its own from `requirements.txt`.
- `requirements.txt` — pinned Telethon version for the server install.
- `DEPLOY.md` — exact commands to install and start this on a fresh Ubuntu
  EC2/VPS. That is the deployment target; nothing here runs on the machine
  that built it.
- `config.json` — your settings and secrets (chmod 600). Never share it.
- `config.example.json` — same shape, with placeholders.
- `state.json` — created at runtime: the last forwarded message id (dedupe).
- `tg_session.session` — created on first login: the Telethon session (chmod 600).
- `forward.log` — every forward, with timestamps.
- `tg-forwarder.service` — systemd unit (draft, not enabled yet).

## Config

Copy `config.example.json` to `config.json` and fill in:

| Field | What it is | Where to get it |
|---|---|---|
| `api_id` | Telegram API id (integer) | https://my.telegram.org → API development tools |
| `api_hash` | Telegram API hash | same page as `api_id` |
| `phone` | The Telegram account's phone number, e.g. `+234...` | the account subscribed to the channel |
| `channels` | seed list, e.g. `[-1002584459162, -1001685334248]` | only used when `channels.txt` doesn't exist — the file is the live list |
| `channel` | legacy single channel | only used when neither `channels.txt` nor `channels` exists |
| `discord_webhook_url` | Webhook for Discord channel #telegram-alpha | Discord → channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL |
| `session_name` | `tg_session` | name of the session file (no extension) |
| `state_file` | empty = `state.json` in this folder | optional |

`api_id`, `api_hash`, the webhook URL and the phone number come from the user.
Nothing else in this folder holds a secret.

## First run (interactive login, once)

Run it in a terminal where you can type. Telethon asks for the login code
Telegram sends to the account, and for the 2FA password if the account has
one. The session file is saved after that, so later runs never ask again.

```sh
cd ~/workspace/tg-forwarder
./venv/bin/python forward.py
```

What you will see:

```text
Please enter your phone (or press Enter to skip): +234...
Please enter the code you received: 12345
Signed in successfully as @username
watching channel: Jieun's Top Blasting (id -1002584459162)
listening for new messages...
```

If the code arrives but the login still fails, check the phone number format
(`+` then country code, no spaces) and that the `api_id`/`api_hash` match the
app at my.telegram.org.

## Running it persistently (systemd, on your EC2)

This package is deployed to the user's own EC2/VPS — see [DEPLOY.md](DEPLOY.md)
for the exact commands. The draft unit is `tg-forwarder.service`
(`User=ubuntu`, paths under `/home/ubuntu/tg-forwarder`). Do the first
interactive login (step 4 in DEPLOY.md) **before** enabling the service, so
it never blocks waiting for a code. No service is enabled or started on the
machine that built this package.

## How forwarding works

- The script subscribes to `NewMessage` events and forwards only messages
  from channels in the current watch set (`channels.txt`, re-read every 60s).
- For each new message it POSTs an X Watcher-style embed card to the Discord webhook:
  - `@everyone` as the message content
  - a card with author "Jieun's Top Blasting", title "New post — @JieunTopBlast"
    (clickable, links to `https://t.me/JieunTopBlast/<message_id>`), the message
    text (or photo caption), the view count, and a "Telegram" footer with the
    post time
  - photos are downloaded from Telegram and uploaded with the post, so the
    image shows inside the card; videos/documents are attached as files
    (Discord shows them inline); media over 8 MB is skipped with a note
- Message types handled: plain text, photo/video/document with a caption,
  forwarded posts (marked `Forwarded from <name>:`), and media with no text
  (posted as `[photo - no text]` plus the link).
- Embed descriptions are capped at 4096 characters; long texts are truncated
  with `(truncated)` and the link is always kept.
- A Discord 429 (rate limit) is retried once after the `Retry-After` delay.

## Dedupe and restarts

- `state.json` stores the highest message id already forwarded, per channel.
- On startup the script catches up on messages posted while it was away
  (up to the last 20), oldest first, skipping anything already forwarded.
- On the very first run for a channel it sets the baseline to the latest message instead,
  so old history is never dumped into Discord.
- A restart never re-posts an old message.
- Removing a channel from `channels.txt` stops watching it within 60s;
  re-adding it later resumes from where it left off (catch-up, no duplicates).

## Dry run (no credentials needed)

Validates the config and prints exactly what would be posted for four sample
messages, without touching Telegram or Discord:

```sh
cd ~/workspace/tg-forwarder
./venv/bin/python forward.py --dry-run
```

## Safety notes

- The session file is as powerful as being logged in as the account. Keep it
  chmod 600, never share it, never paste it anywhere.
- This script only **reads** Telegram. It never posts, likes, joins or leaves
  anything.
- Telegram can limit accounts used by automation. This script is read-only
  and quiet (one event subscription, no polling), which is the lowest-risk way
  to watch a channel.
- If Telegram ever asks for a new login code on a restart, run it once
  interactively again instead of letting the service loop on it.
