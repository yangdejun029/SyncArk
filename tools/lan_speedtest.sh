#!/bin/bash
# 同舟链路分层测速：iperf3(线路) → ssh dd(加密管道) → rsync 大文件(单流) → rsync 小文件(元数据)
# 用法: ./lan_speedtest.sh <对端IP> [ssh端口] [ssh用户]
set -u
PEER=${1:?用法: lan_speedtest.sh <对端IP> [端口] [用户]}
PORT=${2:-22}; USER=${3:-root}; SSH="ssh -p $PORT -o StrictHostKeyChecking=no $USER@$PEER"
SIZE_MB=${SIZE_MB:-2048}; SMALL_N=${SMALL_N:-5000}
hr(){ printf '%s\n' "──────── $1 ────────"; }
mbps(){ awk -v s="$1" -v m="$2" 'BEGIN{printf "%.1f MB/s (%.0f Mbps)", m/s, m*8/s}'; }

hr "0. 对端信息"; $SSH 'uname -sr; nproc; grep -m1 "model name" /proc/cpuinfo | cut -d: -f2; \
  for i in /sys/class/net/*/speed; do echo -n "$i "; cat $i; done 2>/dev/null | grep -v 4294967295' 2>&1 | head -12

hr "1. iperf3 线路带宽（需两端有 iperf3，没有就跳过）"
if command -v iperf3 >/dev/null && $SSH 'command -v iperf3' >/dev/null 2>&1; then
  $SSH 'pkill -f "iperf3 -s" 2>/dev/null; (iperf3 -s -1 -D)' >/dev/null 2>&1; sleep 1
  iperf3 -c "$PEER" -p 5201 -t 10 -P 1 2>&1 | tail -4
  $SSH 'pkill -f "iperf3 -s" 2>/dev/null' >/dev/null 2>&1
else echo "跳过：有一端没装 iperf3"; fi

hr "2. SSH 加密管道（dd -> ssh cat），纯 CPU/加密开销"
for C in aes128-gcm@openssh.com aes128-ctr chacha20-poly1305@openssh.com; do
  S=$(date +%s.%N)
  dd if=/dev/zero bs=1M count=$SIZE_MB 2>/dev/null | ssh -p "$PORT" -c "$C" -o Compression=no \
     -o StrictHostKeyChecking=no "$USER@$PEER" 'cat > /dev/null' 2>/dev/null
  E=$(date +%s.%N)
  printf '  %-32s %s\n' "$C" "$(mbps $(python3 -c "print($E-$S)") $SIZE_MB)"
done

hr "3. rsync 单大文件（--whole-file，不做差量）"
W=$(mktemp -d); fallocate -l ${SIZE_MB}M "$W/big.bin" 2>/dev/null || dd if=/dev/urandom of="$W/big.bin" bs=1M count=$SIZE_MB 2>/dev/null
S=$(date +%s.%N); rsync -a --whole-file -e "ssh -p $PORT -c aes128-gcm@openssh.com -o Compression=no" \
  "$W/big.bin" "$USER@$PEER:/tmp/_st_big.bin"; E=$(date +%s.%N)
printf '  whole-file: %s\n' "$(mbps $(python3 -c "print($E-$S)") $SIZE_MB)"
rm -rf "$W"; $SSH 'rm -f /tmp/_st_big.bin' >/dev/null 2>&1

hr "4. rsync 大量小文件（元数据往返，$SMALL_N 个 4KB）"
W=$(mktemp -d); mkdir -p "$W/s"; for i in $(seq 1 $SMALL_N); do : > "$W/s/f$i"; done
S=$(date +%s.%N); rsync -a --whole-file -e "ssh -p $PORT -c aes128-gcm@openssh.com -o Compression=no" \
  "$W/s/" "$USER@$PEER:/tmp/_st_small/"; E=$(date +%s.%N)
printf '  %s 个: %.1f 个/s\n' "$SMALL_N" "$(python3 -c "print($SMALL_N/($E-$S))")"
rm -rf "$W"; $SSH 'rm -rf /tmp/_st_small' >/dev/null 2>&1

hr "5. 屏幕输出 vs 到 /dev/null（看 rsync 的 IO 是否被日志/进度拖慢）"
echo "  （对比 3 与 5 的差异，可判断 --info=progress2 的开销）"
