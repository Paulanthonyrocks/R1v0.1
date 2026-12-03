#!/usr/bin/env python3
"""Probe the browser-REST chain through a live tunnel (cloudflared/loca.lt/...).

Run from ANY box against the current tunnel URL:

    TUNNEL_AUTH_TOKEN_FILE=backend/keys/tunnel_auth.token \
        python3 backend/scripts/verify_tunnel_rest.py https://<sub>.trycloudflare.com

Checks, in browser order:
  1. GET /health (open path) -> 200
  2. OPTIONS preflight with Origin + Access-Control-Request-Method/Headers and
     NO secret (browsers cannot send custom headers on a preflight) -> 2xx with
     Access-Control-Allow-Origin echoing the origin and x-tunnel-auth allowed
  3. GET /api/v1/vehicles/global/list WITHOUT the secret -> 401 "Tunnel
     authentication required." WITH ACAO headers (a real 401, not an opaque
     CORS block)
  4. Same GET WITH X-Tunnel-Auth -> not a tunnel 401 (200/503/... depending on
     firebase/DB state; the tunnel gate is what is being proven)

Exit 0 = all pass. The secret is read from TUNNEL_AUTH_TOKEN or
TUNNEL_AUTH_TOKEN_FILE (same precedence as the backend) and is never printed.

Stdlib only (urllib) so it runs in any venv.
"""
import json
import os
import sys
import urllib.request
import urllib.error

PROBE_PATH = "/api/v1/vehicles/global/list"


def load_token():
    tok = os.getenv("TUNNEL_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    path = os.getenv("TUNNEL_AUTH_TOKEN_FILE", "").strip()
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    return None


def request(base, method, path, headers=None):
    req = urllib.request.Request(base.rstrip("/") + path, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except urllib.error.URLError as e:
        return None, {}, str(e).encode()


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    base = sys.argv[1]
    origin = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:3000"
    token = load_token()
    if not token:
        print("FAIL no token: set TUNNEL_AUTH_TOKEN or TUNNEL_AUTH_TOKEN_FILE")
        return 1

    fails = []

    def check(name, cond, extra=""):
        print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
        if not cond:
            fails.append(name)

    # 1. open health path
    st, hd, body = request(base, "GET", "/health")
    check("GET /health open -> 200", st == 200, f"status={st}")

    # 2. preflight, no secret possible
    st, hd, body = request(base, "OPTIONS", PROBE_PATH, headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization, content-type, x-tunnel-auth",
    })
    acao = hd.get("Access-Control-Allow-Origin") or hd.get("access-control-allow-origin")
    acah = (hd.get("Access-Control-Allow-Headers") or hd.get("access-control-allow-headers") or "").lower()
    check("preflight 2xx without secret", st is not None and 200 <= st < 300, f"status={st}")
    check("preflight ACAO echoes origin", acao == origin, f"acao={acao}")
    check("preflight allows x-tunnel-auth", "x-tunnel-auth" in acah, acah[:120])

    # 3. real request without secret -> tunnel 401 WITH CORS headers
    st, hd, body = request(base, "GET", PROBE_PATH, headers={"Origin": origin})
    acao = hd.get("Access-Control-Allow-Origin") or hd.get("access-control-allow-origin")
    check("GET no token -> 401", st == 401, f"status={st}")
    check("401 body is the tunnel gate", b"Tunnel authentication required" in body, body[:80])
    check("401 carries ACAO (browser sees 401, not CORS block)", acao == origin, f"acao={acao}")

    # 4. real request with the header secret -> past the tunnel gate
    st, hd, body = request(base, "GET", PROBE_PATH, headers={
        "Origin": origin, "X-Tunnel-Auth": token,
    })
    check("GET with X-Tunnel-Auth passes tunnel gate", st != 401, f"status={st} body={body[:80]}")

    print()
    if fails:
        print("FAILURES:", fails)
        return 1
    print("ALL CHECKS PASSED -- browser REST through the tunnel works end to end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
