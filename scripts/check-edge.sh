#!/usr/bin/env bash
set -euo pipefail

TARGET_IP="${1:?usage: check-edge.sh <target-ip> [port] [count] [iface]}"
TARGET_PORT="${2:-443}"
COUNT="${3:-200}"
IFACE="${4:-ens3}"
OUT_DIR="/var/log/edge-check"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
exec 9>/run/lock/check-edge.lock
if ! flock -n 9; then
  echo "Another edge diagnostic is already running" >&2
  exit 75
fi

if [[ ! "$TARGET_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
  echo "TARGET_IP must be an IPv4 address" >&2
  exit 2
fi
IFS=. read -r -a octets <<<"$TARGET_IP"
for octet in "${octets[@]}"; do
  if ((10#$octet > 255)); then
    echo "TARGET_IP contains an invalid IPv4 octet" >&2
    exit 2
  fi
done
if [[ ! "$TARGET_PORT" =~ ^[0-9]{1,5}$ ]] || ((10#$TARGET_PORT < 1 || 10#$TARGET_PORT > 65535)); then
  echo "TARGET_PORT must be between 1 and 65535" >&2
  exit 2
fi
if [[ ! "$COUNT" =~ ^[0-9]{1,4}$ ]] || ((10#$COUNT < 1 || 10#$COUNT > 1000)); then
  echo "COUNT must be between 1 and 1000" >&2
  exit 2
fi
if [[ ! "$IFACE" =~ ^[[:alnum:]_.:-]{1,15}$ || ! -d "/sys/class/net/$IFACE" ]]; then
  echo "IFACE is invalid or does not exist" >&2
  exit 2
fi

REPORT="${OUT_DIR}/check_${TARGET_IP}_${TS}.log"
mkdir -p "$OUT_DIR"
chmod 0750 "$OUT_DIR"

{
  echo "=== UTC: ${TS} | TARGET: ${TARGET_IP}:${TARGET_PORT} | COUNT: ${COUNT} ==="
  echo "--- uptime & load ---"
  uptime

  echo "--- sysctl & conntrack ---"
  sysctl -n net.core.default_qdisc net.ipv4.tcp_congestion_control \
    net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max 2>/dev/null || true

  echo "--- interface counters (${IFACE}) ---"
  ip -s link show dev "$IFACE" 2>/dev/null || true

  echo "--- softnet_stat ---"
  cat /proc/net/softnet_stat

  echo "--- dmesg (balloon / net / oom) ---"
  dmesg -T 2>/dev/null | grep -iE 'balloon|drop|conntrack|oom|link|softirq' | tail -n 20 || true

  echo "--- mtr ICMP ---"
  if command -v mtr >/dev/null 2>&1; then
    mtr -rwzc "$COUNT" -- "$TARGET_IP" 2>&1 || true
  else
    echo "mtr is not installed"
  fi

  echo "--- mtr TCP :${TARGET_PORT} ---"
  if command -v mtr >/dev/null 2>&1; then
    mtr -rwzbc "$COUNT" -T -P "$TARGET_PORT" -- "$TARGET_IP" 2>&1 || true
  else
    echo "mtr is not installed"
  fi
} | tee "$REPORT"

echo "Saved: $REPORT"
