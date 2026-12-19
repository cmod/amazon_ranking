#!/usr/bin/env bash
# Run amazon.py with HTTP/HTTPS traffic routed through a temporary, unprivileged
# userspace Tailscale instance pointed at a Tailscale exit node (default: zaimokunas).
#
# Does not touch the host's kernel routing table, requires no root/sudo, and
# shuts down tailscaled cleanly on exit.
#
# Usage:
#   ./scripts/run_with_exit_proxy.sh --output-dir /var/www/specialprojects.jp/public_html/amazon
#
# Environment overrides:
#   TAILSCALE_EXIT_NODE  Exit node Tailscale IP/name (default: 100.82.160.38)
#   TAILSCALE_PROXY_PORT Localhost HTTP proxy port (default: 1055)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATEDIR="$ROOT/data/tailscale-proxy"
SOCK="/tmp/tailscale-amazon-proxy-$$.sock"
LOG="/tmp/tailscale-amazon-proxy.log"
EXIT_NODE="${TAILSCALE_EXIT_NODE:-100.82.160.38}"
PORT="${TAILSCALE_PROXY_PORT:-1055}"

mkdir -p "$STATEDIR"
chmod 700 "$STATEDIR"

TS_PID=""
cleanup() {
    if [[ -n "$TS_PID" ]] && kill -0 "$TS_PID" 2>/dev/null; then
        kill "$TS_PID" 2>/dev/null || true
        wait "$TS_PID" 2>/dev/null || true
    fi
    rm -f "$SOCK"
}
trap cleanup EXIT INT TERM

tailscaled \
    --tun=userspace-networking \
    --statedir="$STATEDIR" \
    --socket="$SOCK" \
    --outbound-http-proxy-listen="127.0.0.1:$PORT" \
    --port=0 \
    </dev/null >"$LOG" 2>&1 &
TS_PID=$!

# Wait for the local control socket to appear
for _ in $(seq 1 30); do
    if [[ -S "$SOCK" ]]; then
        break
    fi
    sleep 0.5
done

if [[ ! -S "$SOCK" ]]; then
    echo "error: tailscaled proxy socket did not appear (see $LOG)" >&2
    exit 1
fi

tailscale --socket="$SOCK" up \
    --hostname=amazon-ranking-proxy \
    --exit-node="$EXIT_NODE" >/dev/null

# Wait briefly for proxy listener to accept connections
for _ in $(seq 1 20); do
    if bash -c "exec 3<>/dev/tcp/127.0.0.1/$PORT" 2>/dev/null; then
        break
    fi
    sleep 0.25
done

HTTPS_PROXY="http://127.0.0.1:$PORT" \
HTTP_PROXY="http://127.0.0.1:$PORT" \
NO_PROXY="127.0.0.1,localhost" \
    "$ROOT/venv/bin/python" "$ROOT/amazon.py" "$@"
