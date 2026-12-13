# 先编一个带阿里云 DNS 插件的 Caddy：运营商封了 80/443 时，证书只能靠 DNS 验证签，
# 官方 caddy 二进制里没有 DNS 插件，必须用 xcaddy 自己编一份。
FROM golang:1.22-alpine AS caddybuild
RUN apk add --no-cache git ca-certificates \
 && go install github.com/caddyserver/xcaddy/cmd/xcaddy@latest \
 && xcaddy build v2.8.4 --with github.com/caddy-dns/alidns

FROM alpine:3.20

# rsync      增量同步引擎
# openssh    sshd 当接收端，ssh 客户端当发送端
# iproute2   算本机网段，做局域网自动发现
# python3    Web 控制台（纯标准库，零第三方依赖）
# caddy      总舵公网模式用的 HTTPS 反代（上面那阶段编好的，带阿里云 DNS 插件）
# rclone     网盘同步（一百多种后端：阿里云盘、百度网盘、OneDrive、S3、WebDAV…）
# py3-paramiko 内置 SFTP 引擎（对端推拉、经本机中转全靠它，缺了整个「对端」都不工作）
RUN apk add --no-cache \
        bash \
        python3 \
        py3-paramiko \
        py3-cryptography \
        rclone \
        rsync \
        openssh-client \
        openssh-server \
        iproute2 \
        curl \
        tini \
        tzdata \
    && mkdir -p /app /opt/lansync /data /ssh /config /run/sshd

COPY --from=caddybuild /go/caddy /usr/bin/caddy
COPY app/ /app/
COPY scripts/ /opt/lansync/
RUN chmod +x /opt/lansync/*.sh

ENV WEB_PORT=18089 \
    HUB_PORT=18443 \
    SSH_PORT=19722 \
    SSH_DIR=/ssh \
    SYNC_USER=lansync \
    PUID=1000 \
    PGID=1000 \
    TZ=Asia/Shanghai

VOLUME ["/data", "/ssh", "/config"]
# rclone 的配置默认放 /config/rclone/rclone.conf，和容器一起走，重启不丢
ENV RCLONE_CONFIG=/config/rclone/rclone.conf
EXPOSE 18089 19722 18443 80 443

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fs "http://127.0.0.1:${WEB_PORT}/api/info" >/dev/null || exit 1

ENTRYPOINT ["/sbin/tini", "--", "/opt/lansync/entrypoint.sh"]