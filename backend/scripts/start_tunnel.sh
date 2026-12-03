#!/usr/bin/env bash
# Start a cloudflared QUICK tunnel to the local backend and print the public URL.
#
# Run THIS on the Kaggle box AFTER the backend is up on :8000:
#   bash backend/scripts/start_tunnel.sh
# Prints the https://<random>.trycloudflare.com URL (also in /tmp/cloudflared.log).
# Then run THIS locally to point the dashboard at it:
#   hosting/scripts/set-tunnel-url.sh <url>
#
# Why cloudflared and not loca.lt: loca.lt's edge answers CORS preflights and its
# password interstitial (511) itself, so browser REST dies with opaque CORS errors
# while WS upgrades slip through -- the dashboard ran on WS-only life support.
# cloudflared quick tunnels have no interstitial; preflights reach the app, which
# answers them from its allowlist (trycloudflare.com is allowlisted in main.py).
#
# NOTE: every start gets a NEW random subdomain -- that is why
# hosting/scripts/set-tunnel-url.sh exists (the Next proxy re-reads .env.local per
# request, so updating it applies on the next request, no restart).

set -u
PORT="${1:-8000}"
LOG=/tmp/cloudflared.log

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared not found. Install with:"
  echo "  wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O /usr/local/bin/cloudflared && chmod +x /usr/local/bin/cloudflared"
  exit 1
fi

pkill -f "cloudflared tunnel" 2>/dev/null || true
sleep 1
: > "$LOG"
nohup cloudflared tunnel --url "http://localhost:${PORT}" --no-autoupdate >"$LOG" 2>&1 &
echo "cloudflared pid $! -> $LOG"

echo "waiting for tunnel URL..."
URL=""
for i in $(seq 1 30); do
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | head -1 || true)
  [ -n "$URL" ] && break
  sleep 1
done

if [ -z "$URL" ]; then
  echo "no trycloudflare URL in $LOG yet -- tail it:"; tail -20 "$LOG"; exit 1
fi

echo
echo "TUNNEL_URL=$URL"
echo
echo "Now, on the LOCAL dashboard box:"
echo "  hosting/scripts/set-tunnel-url.sh $URL"
echo "  (no dev-server restart needed: the /api/v1 proxy re-reads .env.local per request;"
echo "   the browser WS URL refreshes via HMR)"
echo
echo "Then verify the full browser-REST chain from any box:"
echo "  TUNNEL_AUTH_TOKEN_FILE=backend/keys/tunnel_auth.token \\"
echo "    python3 backend/scripts/verify_tunnel_rest.py $URL"
