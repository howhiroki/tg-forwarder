# Deploying on an Ubuntu EC2 (or any Ubuntu VPS)

The forwarder runs on **your server**, not on the machine that built it.
Copy the files, install Python, do the one-time Telegram login, then let
systemd keep it running.

Assumes a fresh Ubuntu 22.04/24.04 server where you log in as `ubuntu`.
If your username or folder is different, replace `ubuntu` and
`/home/ubuntu/tg-forwarder` in the commands below.

## 1. Copy the files to the server

From your own computer (the folder contains `forward.py`, `requirements.txt`,
`config.example.json`, `tg-forwarder.service`, `README.md` and this file):

```sh
scp -r tg-forwarder ubuntu@YOUR_SERVER_IP:/home/ubuntu/tg-forwarder
```

Do **not** copy a `venv/` folder if one exists — virtualenvs are not
portable. The server builds its own in the next step.

## 2. Install Python and the dependencies

On the server:

```sh
sudo apt update && sudo apt install -y python3 python3-venv python3-pip
cd ~/tg-forwarder
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

## 3. Fill in the config

```sh
cp config.example.json config.json
chmod 600 config.json
nano config.json
```

Fill in `api_id` and `api_hash` (from https://my.telegram.org → API
development tools), `phone` (the Telegram account subscribed to the
channel, e.g. `+234...`), and `discord_webhook_url` (Discord → #telegram-alpha
channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL).
The channels to watch live in `channels.txt` (one per line, `@username` or
`-100...` id) — add more later with `tadd @channel`, no restart needed.

Check the config without connecting anywhere:

```sh
./venv/bin/python forward.py --dry-run
```

It should say `config status: VALID` and print sample payloads.

## 4. First run — interactive Telegram login (once)

Run it in the terminal and stay there. Telethon asks for the login code
Telegram sends to the account, and the 2FA password if the account has one.
The session file is saved after that, so later runs never ask again.

```sh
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

Press `Ctrl+C` to stop it once you see `listening for new messages...`.
The session file `tg_session.session` now exists — keep it chmod 600 and
never share it; it is as powerful as being logged in as the account.

## 5. Start it as a service

Do this **after** step 4, so the service never blocks waiting for a code.

```sh
sudo cp ~/tg-forwarder/tg-forwarder.service /etc/systemd/system/tg-forwarder.service
sudo systemctl daemon-reload
sudo systemctl enable --now tg-forwarder
```

## 6. Verify it is running

```sh
sudo systemctl status tg-forwarder
tail -f ~/tg-forwarder/forward.log
```

Send a test: the next message in @JieunTopBlast should appear in Discord
#telegram-alpha within a few seconds, tagged @everyone, with a link back to
the Telegram post.

## Managing it

```sh
sudo systemctl stop tg-forwarder      # stop
sudo systemctl start tg-forwarder     # start
sudo systemctl restart tg-forwarder   # restart (e.g. after editing config.json)
sudo systemctl status tg-forwarder    # check health
sudo journalctl -u tg-forwarder -n 50 # recent logs if forward.log is empty
```

If Telegram ever asks for a new login code on a restart, stop the service,
run step 4 once interactively again, then start the service.

## What runs where

- EC2: `forward.py` + venv + `config.json` + `tg_session.session` + `state.json`.
- Nothing runs on the machine that built this package. No service was
  enabled or started there.
