#!/usr/bin/env bash
# 容器启动：先把 sshd（接收端）拉起来，再把 Web 控制台跑起来
set -uo pipefail

SSH_PORT="${SSH_PORT:-19722}"
ALLOW_RECEIVE="${ALLOW_RECEIVE:-1}"

log() { printf '[%s] [init] %s\n' "$(date '+%F %T')" "$*"; }

# 总舵模式：只起管理面，不建同步账号、不开 sshd、不碰 /data，直接退出走管理台
if [ "${SYNCARK_ROLE:-}" = "hub" ]; then
    mkdir -p /config
    if [ "${HUB_TLS:-}" = "1" ] && [ -n "${HUB_DOMAIN:-}" ]; then
        TLS_PORT="${HUB_TLS_PORT:-8443}"
        if [ "${HUB_DNS:-}" = "alidns" ] && [ -n "${ALIYUN_ACCESS_KEY_ID:-}" ] \
           && [ -n "${ALIYUN_ACCESS_KEY_SECRET:-}" ]; then
            log "总舵公网模式：DNS 验证签发 ${HUB_DOMAIN} 证书（不占 80/443），HTTPS 端口 ${TLS_PORT}"
            CHALLENGE='tls {
        dns alidns {
            access_key_id {$ALIYUN_ACCESS_KEY_ID}
            access_key_secret {$ALIYUN_ACCESS_KEY_SECRET}
        }
    }'
        else
            log "总舵公网模式：为 ${HUB_DOMAIN} 申请证书（需要 80/443 能进来），HTTPS 端口 ${TLS_PORT}"
            CHALLENGE=''
        fi
        cat > /config/Caddyfile <<CADDY
{
    admin off
    https_port ${TLS_PORT}
    auto_https disable_redirects
    email ${HUB_ACME_EMAIL:-admin@${HUB_DOMAIN}}
}
${HUB_DOMAIN} {
    encode gzip
    ${CHALLENGE}
    reverse_proxy 127.0.0.1:${HUB_PORT:-18443} {
        header_up X-Forwarded-Proto {scheme}
        header_up X-Real-IP {remote_host}
    }
}
CADDY
        CADDY_DATA=/config/caddy
        mkdir -p "$CADDY_DATA"
        XDG_DATA_HOME="$CADDY_DATA" XDG_CONFIG_HOME="$CADDY_DATA" \
            caddy run --config /config/Caddyfile --adapter caddyfile \
            >/config/caddy.log 2>&1 &
        sleep 1
        if ! grep -q "serving initial configuration" /config/caddy.log 2>/dev/null; then
            log "Caddy 没起来，最近几行日志："
            tail -n 8 /config/caddy.log 2>/dev/null || true
        fi
        log "证书日志：/config/caddy.log"
    else
        log "总舵模式：只起管理控制台（不启动接收端）"
    fi
    cd /app || exit 1
    exec python3 -m hub.hubapp
fi

mkdir -p /data /ssh /config /root/.ssh
chmod 700 /root/.ssh

# 挂载进来的卷，属主/权限经常不对：Docker 自动建的目录是 root:root 0777 或更糟的 000，
# 新存储空间、Windows 共享、NFS 挂载也都各有一套权限。容器里的同步账号（PUID/PGID）
# 只要写不进 /data，第一次同步就会 Permission denied，而且报错完全看不出原因。
# 这里只修顶层和一级子目录，不递归整棵树 —— 几十万文件全 chown 一遍会让启动卡几分钟。
fix_perm() {
    d="$1"
    [ -d "$d" ] || return 0
    chown "${PUID}:${PGID}" "$d" 2>/dev/null || true
    chmod u+rwx "$d" 2>/dev/null || true
    find "$d" -mindepth 1 -maxdepth 1 -type d -print 2>/dev/null | while read -r sub; do
        chown "${PUID}:${PGID}" "$sub" 2>/dev/null || true
        chmod u+rwx "$sub" 2>/dev/null || true
    done
}

for _d in /data /config /ssh; do
    fix_perm "$_d"
done
# 顺手记一条：如果 /data 原本是 000 这种，使用者看日志就知道是被这里修好的
log "数据目录权限已核对（${PUID}:${PGID}）"

if [ "$ALLOW_RECEIVE" = "1" ]; then
    if bash /opt/lansync/setup-sshd.sh; then
        log "接收端已就绪（端口 $SSH_PORT）"
    else
        log "接收端初始化失败，Web 控制台照常可用，可在设置里排查"
    fi
else
    log "ALLOW_RECEIVE=0，本次不开启接收端"
fi

# 总舵模式：只起管理面，不建同步账号、不开 sshd、不碰 /data
if [ "${SYNCARK_ROLE:-}" = "hub" ]; then
    log "总舵模式：不启动接收端，只起管理控制台"
    cd /app || exit 1
    exec python3 -m hub.hubapp
fi

log "启动 Web 控制台"
exec python3 /app/app.py