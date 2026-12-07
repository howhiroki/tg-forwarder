#!/usr/bin/env bash
# Upgrade the live tg-forwarder on the EC2 to the channels.txt version:
# channels are added with `tadd @channel` and picked up within 60s,
# no restart, no reinstall (like the X Watcher's xadd).
#
# Run from the EC2 home directory (one command):
#   git clone https://github.com/howhiroki/tg-forwarder.git /tmp/tg-forwarder-upgrade \
#     && bash /tmp/tg-forwarder-upgrade/install.sh
#
# What it does, in order:
#   1. Backs up the existing ~/tg-forwarder to ~/tg-forwarder.bak-<timestamp>
#   2. Checks the Telegram account is a member of BOTH seed channels (using
#      the existing session — no login prompt). If it is NOT a member of a
#      channel it FAILS CLEARLY, tells you the join link, and restarts
#      NOTHING. Join the channel in Telegram, then run this again.
#   3. Replaces forward.py (and service file) with the new version.
#   4. Updates the live config.json to watch both channels, keeping every
#      secret (api_id, api_hash, phone, webhook, session) untouched.
#   5. Seeds channels.txt with @JieunTopBlast + @og_moves (only if the file
#      doesn't exist yet — your list is never overwritten).
#   6. Installs `tadd` so `tadd @channel` works from anywhere.
#   7. Restarts the tg-forwarder service and shows the log lines proving
#      both channels are being watched.
#
# Nothing here ever prints or uploads a secret. The private key material
# (api_hash, session file) stays on this machine only.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET="$HOME/tg-forwarder"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="$HOME/tg-forwarder.bak-$STAMP"

echo "== tg-forwarder upgrade: JieunTopBlast + og_moves =="

if [ ! -d "$TARGET" ]; then
    echo "ERROR: no existing $TARGET on this machine."
    echo "This upgrade is for the live EC2 forwarder. If this is a fresh install,"
    echo "follow DEPLOY.md instead."
    exit 1
fi

echo "-- backing up $TARGET to $BACKUP"
cp -r "$TARGET" "$BACKUP"
echo "   backup done."

# --- membership check FIRST, before touching the live code ---
echo "-- checking Telegram membership of both channels (existing session)..."
PY="$TARGET/venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="python3"
fi
cp "$REPO_DIR/check_membership.py" "$TARGET/check_membership.py"
if ! "$PY" "$TARGET/check_membership.py"; then
    echo ""
    echo "UPGRADE STOPPED. The live forwarder was NOT changed and NOT restarted."
    echo "Your backup is at $BACKUP."
    exit 1
fi

# --- replace the code ---
echo "-- installing new forward.py + service file..."
cp "$REPO_DIR/forward.py" "$TARGET/forward.py"
cp "$REPO_DIR/requirements.txt" "$TARGET/requirements.txt"
cp "$REPO_DIR/config.example.json" "$TARGET/config.example.json"
cp "$REPO_DIR/tg-forwarder.service" "$TARGET/tg-forwarder.service"
cp "$REPO_DIR/check_membership.py" "$TARGET/check_membership.py"
cp "$REPO_DIR/tadd" "$TARGET/tadd"
chmod +x "$TARGET/tadd"
cp "$REPO_DIR/README.md" "$TARGET/README.md" 2>/dev/null || true
cp "$REPO_DIR/DEPLOY.md" "$TARGET/DEPLOY.md" 2>/dev/null || true
chmod 600 "$TARGET/forward.py" 2>/dev/null || true

# --- install tadd on PATH so `tadd @channel` works from anywhere ---
if sudo ln -sf "$TARGET/tadd" /usr/local/bin/tadd 2>/dev/null; then
    echo "-- tadd installed: run 'tadd @channel' from anywhere"
else
    echo "-- (could not link /usr/local/bin/tadd — use ~/tg-forwarder/tadd instead)"
fi

# --- seed channels.txt (never overwrite an existing list) ---
if [ ! -f "$TARGET/channels.txt" ]; then
    cp "$REPO_DIR/channels.txt" "$TARGET/channels.txt"
    echo "-- channels.txt seeded with @JieunTopBlast + @og_moves"
else
    echo "-- channels.txt already exists, left as-is"
fi

# --- update live config.json: add "channels", keep all secrets ---
echo "-- updating $TARGET/config.json to watch both channels (secrets untouched)..."
"$PY" - "$TARGET/config.json" <<'PYEOF'
import json, sys, os
path = sys.argv[1]
with open(path, "r", encoding="utf-8") as f:
    cfg = json.load(f)
cfg["channels"] = [-1002584459162, -1001685334248]
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, sort_keys=True)
os.chmod(path, 0o600)
print("   config.json now watches: @JieunTopBlast and @og_moves")
PYEOF

# --- migrate state.json to per-channel format (forward.py also does this) ---
"$PY" - "$TARGET/state.json" <<'PYEOF' || true
import json, sys, os
path = sys.argv[1]
if not os.path.exists(path):
    print("   no state.json yet (first run will set baselines)")
    sys.exit(0)
with open(path, "r", encoding="utf-8") as f:
    raw = json.load(f)
if isinstance(raw, dict) and isinstance(raw.get("last_seen_id"), int):
    new = {"last_seen": {"-1002584459162": raw["last_seen_id"]}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(new, f)
    os.chmod(path, 0o600)
    print("   state.json migrated to per-channel format (Jieun baseline kept)")
else:
    print("   state.json already per-channel (or empty), left as-is")
PYEOF

# --- dependencies (venv already exists on the live box; refresh just in case) ---
if [ -x "$TARGET/venv/bin/pip" ]; then
    "$TARGET/venv/bin/pip" install -q -r "$TARGET/requirements.txt" || echo "   (pip refresh failed — continuing, Telethon is already installed)"
fi

# --- restart + prove it ---
echo "-- restarting tg-forwarder service..."
sudo cp "$TARGET/tg-forwarder.service" /etc/systemd/system/tg-forwarder.service
sudo systemctl daemon-reload
sudo systemctl restart tg-forwarder
sleep 5
echo "-- service status:"
sudo systemctl is-active tg-forwarder
echo ""
echo "-- log (should show BOTH channels being watched):"
sleep 3
grep -E "watching channel|logged in as|listening" "$TARGET/forward.log" | tail -5
echo ""
echo "== done. Verify: the next post in @JieunTopBlast OR @og_moves should"
echo "   appear in Discord #telegram-alpha within seconds, tagged @everyone."
echo "   To add a channel later, just run:  tadd @channel"
echo "   (picked up within 60s, no restart, no reinstall)"
echo "   Backup of the old version: $BACKUP"
