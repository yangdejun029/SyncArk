#!/bin/sh
# 同舟 SyncArk 主机探针 · 一键安装
#
# 用法（在 NAS / Linux 宿主机上执行，控制台里能直接复制到带令牌的完整命令）：
#   curl -fsSL http://<NAS_IP>:18089/agent/install.sh | sudo sh -s -- \
#       --url http://127.0.0.1:18089 --token <令牌>
#
# 它做四件事：装到 /opt/syncark-agent、写一个 600 权限的配置、配开机自启、立刻跑起来。
# 不装任何依赖（只要系统自带 python3），不碰你的盘、不写 NAS 系统配置之外的东西。
#
# 装上之后想确认「到底在不在跑、重启后还会不会自己起来」，跑这一条：
#   curl -fsSL http://<NAS_IP>:18089/agent/install.sh | sudo sh -s -- --status

set -e

URL="${SYNCARK_URL:-http://127.0.0.1:18089}"
TOKEN="${SYNCARK_TOKEN:-}"
DIR=/opt/syncark-agent
LOG=/var/log/syncark-agent.log
MODE=install

while [ $# -gt 0 ]; do
  case "$1" in
    --url) URL="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --dir) DIR="$2"; shift 2 ;;
    --status) MODE=status; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) shift ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { say "✗ $*"; exit 1; }

PLAT=generic
[ -f /etc/synoinfo.conf ] && PLAT=synology
[ -d /run/systemd/system ] && [ "$PLAT" = "generic" ] && PLAT=systemd

running() {
  ps -ef 2>/dev/null | grep "[s]yncark-agent.py" >/dev/null 2>&1 && return 0
  ps w 2>/dev/null | grep "[s]yncark-agent.py" >/dev/null 2>&1
}

agent_pid() {
  ps -ef 2>/dev/null | grep "[s]yncark-agent.py" | awk '{print $2}' | head -n 1
}

# 自启装没装上：装完要能自己检查，别等用户重启 NAS 才发现探针不见了
autostart_state() {
  case "$PLAT" in
    synology)
      if [ -x /usr/local/etc/rc.d/syncark-agent.sh ]; then
        say "✓ 开机自启：/usr/local/etc/rc.d/syncark-agent.sh（DSM 开机会执行它）"
        return 0
      fi
      say "! 开机自启没装上：/usr/local/etc/rc.d/syncark-agent.sh 不存在，重启 NAS 后探针不会自己起来"
      return 1
      ;;
    systemd)
      st="$(systemctl is-enabled syncark-agent 2>/dev/null || true)"
      if [ "$st" = "enabled" ]; then
        say "✓ 开机自启：systemd 已设为 enabled"
        return 0
      fi
      say "! 开机自启没生效（systemctl is-enabled 返回「${st:-空}」），重启后探针会掉。重跑一次安装命令即可"
      return 1
      ;;
    *)
      say "! 这个系统没认出自启方式，重启后需要手动再跑一次安装命令"
      return 1
      ;;
  esac
}

if [ "$MODE" = "status" ]; then
  say "· 同舟探针自检（装到 $DIR）"
  if running; then
    say "✓ 进程在跑（PID $(agent_pid)）"
  else
    say "✗ 进程没在跑"
  fi
  if [ -f "$DIR/agent.env" ]; then
    set -a; . "$DIR/agent.env" 2>/dev/null || true; set +a
    say "· 控制台：${SYNCARK_URL:-未配置}"
    if [ -z "${SYNCARK_TOKEN:-}" ]; then
      say "✗ 令牌是空的，重跑一次安装命令"
    else
      say "· 令牌：已配置"
    fi
  else
    say "✗ 没找到配置 $DIR/agent.env，这个机器可能还没装过探针"
  fi
  autostart_state || true
  if [ "$PLAT" = "systemd" ]; then
    say "· 日志最后 3 行（journalctl -u syncark-agent）："
    journalctl -u syncark-agent -n 3 --no-pager 2>/dev/null || say "  （没有日志）"
  else
    say "· 日志最后 3 行（$LOG）："
    tail -n 3 "$LOG" 2>/dev/null || say "  （没有日志）"
  fi
  if ! running; then
    say ""
    say "想把探针重新拉起来："
    case "$PLAT" in
      synology) say "  sudo sh /usr/local/etc/rc.d/syncark-agent.sh" ;;
      systemd) say "  sudo systemctl restart syncark-agent" ;;
      *) say "  sudo sh -c 'set -a; . $DIR/agent.env; set +a; nohup python3 $DIR/syncark-agent.py >>$LOG 2>&1 &'" ;;
    esac
  fi
  exit 0
fi

[ "$(id -u)" = "0" ] || die "需要 root 权限。请把命令前面的 sudo 保留，或用 root 再跑一次。"

PY="$(command -v python3 || true)"
[ -n "$PY" ] || die "系统里没有 python3。群晖和飞牛都自带，若是精简系统请先装 python3。"

[ -n "$TOKEN" ] || die "缺令牌。请回控制台「连接与存储 → 主机代理」点『复制安装命令』，整条复制过来。"

say "· 控制台：$URL"
say "· 安装到：$DIR"

mkdir -p "$DIR"

# 两个文件都从控制台取，版本跟着容器走，不用单独升级探针
fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -q "$1" -O "$2"
  else
    die "没有 curl 也没有 wget，取不了文件"
  fi
}

say "· 下载探针…"
fetch "$URL/agent/syncark-agent.py" "$DIR/syncark-agent.py" || die "下载失败，检查控制台地址是否可达：$URL"
fetch "$URL/agent/volumes.py" "$DIR/volumes.py" || die "下载失败：$URL/agent/volumes.py"

# 先确认地址和令牌是对的，别装完了才发现连不上
say "· 试连一次…"
if ! "$PY" "$DIR/syncark-agent.py" --url "$URL" --token "$TOKEN" --once; then
  die "试连失败。请确认控制台地址能在本机打开，令牌没过期（重置过就要重新复制命令）。"
fi

cat > "$DIR/agent.env" <<EOF
SYNCARK_URL=$URL
SYNCARK_TOKEN=$TOKEN
EOF
chmod 600 "$DIR/agent.env"

say "· 配置开机自启（$PLAT）…"

stop_old() {
  ps -ef 2>/dev/null | grep "[s]yncark-agent.py" | awk '{print $2}' | while read p; do
    kill "$p" 2>/dev/null || true
  done
  sleep 1
}

start_now() {
  set -a
  . "$DIR/agent.env"
  set +a
  nohup "$PY" "$DIR/syncark-agent.py" >>"$LOG" 2>&1 &
  echo $! > "$DIR/agent.pid"
}

stop_old

case "$PLAT" in
  synology)
    # DSM 开机执行 /usr/local/etc/rc.d/*.sh；不用套件、不用签名
    cat > /usr/local/etc/rc.d/syncark-agent.sh <<EOF
#!/bin/sh
set -a
. $DIR/agent.env
set +a
nohup $PY $DIR/syncark-agent.py >>$LOG 2>&1 &
EOF
    chmod +x /usr/local/etc/rc.d/syncark-agent.sh
    ;;
  systemd)
    cat > /etc/systemd/system/syncark-agent.service <<EOF
[Unit]
Description=SyncArk host probe (USB / removable volumes)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$DIR/agent.env
ExecStart=$PY $DIR/syncark-agent.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl enable syncark-agent >/dev/null 2>&1 || true
    systemctl restart syncark-agent >/dev/null 2>&1 || true
    ;;
  *)
    # 兜底：直接后台起一个，并提示怎么手动加自启
    start_now
    say "  这个系统没认出自启方式，探针已经跑起来了，但重启后需要手动再执行一次本脚本。"
    ;;
esac

if [ "$PLAT" = "synology" ]; then
  /usr/local/etc/rc.d/syncark-agent.sh
fi

say "· 等 3 秒看结果…"
sleep 3

if running; then
  say "✓ 探针在跑。"
  autostart_state || true
  say "  到控制台「连接与存储 → 主机代理」应能看到在线，插上 U 盘后这里会显示卷。"
  if [ "$PLAT" = "systemd" ]; then
    say "  看日志：journalctl -u syncark-agent -f"
  else
    say "  看日志：$LOG"
  fi
  say "  以后想自查：curl -fsSL $URL/agent/install.sh | sudo sh -s -- --status"
else
  say "✗ 没看到进程。把下面几行发给开发者："
  if [ "$PLAT" = "systemd" ]; then
    journalctl -u syncark-agent -n 20 --no-pager 2>/dev/null || say "  （没有日志）"
  else
    tail -n 20 "$LOG" 2>/dev/null || say "  （没有日志）"
  fi
  exit 1
fi