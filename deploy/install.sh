#!/usr/bin/env bash
# Install / update the copy-trade bot on the EC2 host. Run on the host from ~/copy_trade_bot.
# Touches only ~/copy_trade_bot and /etc/systemd/system/copybot.service. Restarts the copy bot
# if it was running; never touches other services or processes.
set -euo pipefail
cd "$(dirname "$0")/.."
APP=$PWD
UV=${UV:-$HOME/.local/bin/uv}

# Low priority on CPU 0, like the host's other non-MM jobs.
run() { taskset -c 0 nice -n 10 "$@"; }

[ -x .venv/bin/python ] || run "$UV" venv --python python3.12 .venv
run "$UV" pip install --python .venv/bin/python -q -r requirements.txt
run .venv/bin/python -m pytest -q

mkdir -p data logs
[ -f config.yaml ] || cp config.example.yaml config.yaml
[ -f .env ] || { cp .env.example .env; chmod 600 .env; }

sudo install -m 644 deploy/copybot.service /etc/systemd/system/copybot.service
sudo systemctl daemon-reload
sudo systemctl enable copybot.service >/dev/null 2>&1
if systemctl is-active --quiet copybot.service; then
  sudo systemctl restart copybot.service
  echo "copybot restarted"
else
  echo "copybot installed but not running."
  [ -s .env ] && grep -q '^TG_API_ID=.' .env || echo "  1. fill in $APP/.env"
  [ -f data/copybot.session ] || echo "  2. log in to Telegram once: cd $APP && .venv/bin/python -m copybot check"
  echo "  3. sudo systemctl start copybot   (logs: journalctl -u copybot -f, or $APP/logs/copybot.log)"
fi
