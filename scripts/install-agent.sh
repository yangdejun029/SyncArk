#!/usr/bin/env bash
# 同舟 SyncArk 主机代理一键安装（Linux / NAS）
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/yangdejun029/SyncArk/main/scripts/install-agent.sh \
#     | sudo SYNCARK_URL=http://192.168.1.10:18089 bash
set -euo pipefail

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/yangdejun029/SyncArk/main}"
DIR="${SYNCARK_AGENT_DIR:-/opt/syncark-agent}"
URL="${SYNCARK_URL:-}"
TOKEN="${SYNCARK_TOKEN:-}"

say(){ printf '\033[36m%s\033[0m\n' "$*"; }
die(){ printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 root 跑（sudo）"
command -v python3 >/dev/null || die "没找到 python3，先装：apt install python3 / opkg install python3"
command -v rsync   >/dev/null || say "提醒：没找到 rsync，同步时需要它（apt install rsync）"

[ -n "$URL" ] || read -r -p "同舟控制台地址（如 http://192.168.1.10:18089）: " URL
[ -n "$TOKEN" ] || read -r -p "代理 Token（设置页可复制）: " TOKEN
[ -n "$URL" ] && [ -n "$TOKEN" ] || die "地址和 Token 都不能空"

say "装到 $DIR"
mkdir -p "$DIR"
for f in agent/syncark-agent.py app/volumes.py; do
  say "下载 $f"
  curl -fsSL "$REPO_RAW/$f" -o "$DIR/$(basename "$f")" || die "下载失败：$f"
done
chmod +x "$DIR/syncark-agent.py"

# 先跑一次自检，确认连得上
if command -v timeout >/dev/null; then
  SYNCARK_URL="$URL" SYNCARK_TOKEN="$TOKEN" timeout 20 python3 "$DIR/syncark-agent.py" --once --check || \
    die "自检没过，检查地址、Token、以及控制台是否允许内网访问"
fi

if command -v systemctl >/dev/null; then
  cat > /etc/systemd/system/syncark-agent.service <<UNIT
[Unit]
Description=SyncArk Agent
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
Environment=SYNCARK_URL=$URL
Environment=SYNCARK_TOKEN=$TOKEN
ExecStart=/usr/bin/python3 $DIR/syncark-agent.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now syncark-agent
  sleep 2
  systemctl --no-pager --lines=5 status syncark-agent || true
  say "装好了。看日志：journalctl -u syncark-agent -f"
else
  say "没有 systemd，用 crontab 兜底"
  ( crontab -l 2>/dev/null | grep -v syncark-agent
    echo "@reboot cd $DIR && SYNCARK_URL=$URL SYNCARK_TOKEN=$TOKEN python3 $DIR/syncark-agent.py >/dev/null 2>&1"
  ) | crontab -
  say "已写入 crontab（重启后自启）。现在手动先跑起来："
  cd "$DIR" && SYNCARK_URL="$URL" SYNCARK_TOKEN="$TOKEN" nohup python3 "$DIR/syncark-agent.py" >/dev/null 2>&1 &
fi
say "回设置页看「主机代理」那行，应该显示 ● 代理在线"
