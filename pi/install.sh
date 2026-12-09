#!/usr/bin/env bash
# Jarvis's always-on hub on a Raspberry Pi (Raspberry Pi OS, 64-bit). Run it on the Pi:
#   curl -fsSL https://raw.githubusercontent.com/Izu83/Jarvis/main/pi/install.sh | bash
# Run it again any time to update. It installs into ~/jarvis and makes a service that starts with the Pi.
set -euo pipefail
DIR="$HOME/jarvis"
REPO="https://github.com/Izu83/Jarvis.git"

echo "== Installing what the hub needs (asks for your Pi password once)"
sudo apt-get update -qq
sudo apt-get install -y -qq git python3-venv python3-pip >/dev/null
# A headless browser for shops that build their pages with JavaScript (optional, but most big shops do)
sudo apt-get install -y -qq chromium >/dev/null 2>&1 || sudo apt-get install -y -qq chromium-browser >/dev/null 2>&1 || \
  echo "   (No Chromium: pages built by JavaScript will be read without it, which works for most but not all.)"

echo "== Getting Jarvis"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only -q; else git clone -q --depth 50 "$REPO" "$DIR"; fi
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip
"$DIR/.venv/bin/pip" install -q -r "$DIR/pi/requirements.txt"

echo "== Making it start with the Pi"
sudo tee /etc/systemd/system/jarvis-hub.service >/dev/null <<UNIT
[Unit]
Description=Jarvis hub (page watches and reminders that never sleep)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python -m jarvis.hub
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
cd "$DIR"
"$DIR/.venv/bin/python" -m jarvis.hub --setup >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q jarvis-hub
sudo systemctl restart jarvis-hub
sleep 2
systemctl is-active --quiet jarvis-hub && echo "== The hub is running." || { echo "The hub didn't start:"; sudo journalctl -u jarvis-hub -n 20 --no-pager; exit 1; }
echo
"$DIR/.venv/bin/python" -m jarvis.hub --setup
echo "Useful later:  sudo systemctl status jarvis-hub   |   tail -f $DIR/jarvis-hub.log"
