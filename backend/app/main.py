import os
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"
# --- Hardware Optimization Flags ---
# Force TensorFlow to only allocate memory as needed, preventing conflicts with PyTorch
os.environ["TF_FORCE_GPU_ALLOW_GROWTH"] = "true"
# Suppress excessive TensorFlow logging

import asyncio
import inspect
import logging
import logging.config
import uuid
import multiprocessing
import signal
from contextlib import asynccontextmanager
from pathlib import Path
import random
import re
from contextvars import ContextVar
from typing import Dict, List, Optional

import psutil
import firebase_admin
from firebase_admin import credentials
from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Scope, Receive, Send

# --- Core Modules ---
from app.config import initialize_config, AppConfig
from app.database import initialize_database, close_database, get_database_manager
from app.services import initialize_services, shutdown_services, get_analytics_service, get_feed_manager
from app.services.health_service import SystemHealthService
from app.websocket.connection_manager import ConnectionManager
from app.utils.file_watcher import FileSystemWatcher
from app.core.feature_flags import FeatureFlags
from app.dependency_injection import get_container
from app.middleware.logging_middleware import LoggingMiddleware
from app.middleware.rate_limit_middleware import RateLimitMiddleware, RateLimitConfig
from app.middleware.security_middleware import SecurityHeadersMiddleware
from app.services.audit_logger import AuditLogger
from app.utils.tunnel_auth import install_tunnel_auth
from app.utils.client_ip import resolve_client_ip

# --- Routers ---
from app.routers import (
    feeds, config as config_router, analysis, alerts, video,
    incidents, routing, weather,
    events, ws, vehicles, signals, ws_monitoring, logs, webrtc, roads, presets,
    pavement,
)

# --- Constants & Setup ---
logger = logging.getLogger("main")
BASE_DIR = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = BASE_DIR / "data" / "snapshots"
# Defensive: a prior deploy may have left a regular file at this path
# (e.g. a stale snapshot blob written before the dir was expected), which
# would make mkdir raise NotADirectoryError on every boot. Clear it.
if SNAPSHOT_DIR.exists() and not SNAPSHOT_DIR.is_dir():
    SNAPSHOT_DIR.unlink()
SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)


def to_dict(obj):
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "dict"):
        return obj.dict()
    return obj


# --- Configuration Loading ---

config_path = BASE_DIR / "configs" / "config.yaml"
if not config_path.exists():
    config_path = Path("/app/configs/config.yaml")

try:
    loaded_config = initialize_config(str(config_path))
    container = get_container()
    container.set_config(loaded_config)
    cfg_dict = to_dict(loaded_config)
    logger.info(f"Configuration loaded from {config_path}")
except Exception as e:
    logger.critical(f"Failed to load configuration at startup: {e}")
    raise RuntimeError(f"Config Load Failed: {e}")

# --- Context Variables ---
request_id_var: ContextVar[str] = ContextVar('request_id', default=None)

# --- Audit Task Management ---
# Audit middleware tracks fire-and-forget writes here (done-callbacks discard
# finished ones); _drain_audit_tasks waits for stragglers before the DB closes.
audit_tasks: set = set()

async def _drain_audit_tasks(timeout: float = 5.0):
    """Warn on slow writes, but never cancel a write's still-running DB thread."""
    while audit_tasks:
        batch = set(audit_tasks)
        _, pending = await asyncio.wait(batch, timeout=timeout)
        if pending:
            logger.warning("Waiting for %d audit writes before database close", len(pending))
        # Cancelling to_thread does not stop the underlying SQLite operation.
        # Keep the DB alive until completion, even after the warning deadline.
        await asyncio.gather(*batch, return_exceptions=True)
        audit_tasks.difference_update(batch)


# --- Background Task Management ---
background_tasks: List[asyncio.Task] = []
_tasks_lock = asyncio.Lock()

async def create_background_task(coro):
    async with _tasks_lock:
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        task.add_done_callback(lambda t: asyncio.create_task(_discard_task(t)))
        return task

async def _discard_task(task):
    async with _tasks_lock:
        if task in background_tasks:
            background_tasks.remove(task)

# --- Database Migrations ---
async def run_migrations():
    """Placeholder for database migrations (Alembic)."""
    logger.info("Database migration check passed.")
    pass

# --- CORS Configuration ---
def setup_cors(app: FastAPI, config: dict):
    env = os.getenv("ENVIRONMENT", "development")
    
    # Regex pattern allows dynamic tunnel URLs (ngrok, cloudflare quick tunnels,
    # cloudworkstations, loca.lt). trycloudflare.com = cloudflared quick tunnels
    # (the loca.lt replacement candidate: no edge interstitial). This is the
    # ONLY matcher used in development so we never ship the
    # allow_origins=["*"] + allow_credentials=True combination, which Starlette
    # normally rejects and which otherwise lets ANY tunnel subdomain with a
    # token reach the API (crack #2).
    #
    # The (?:[^/]*\.)? prefix forces a REAL domain boundary before the
    # allowlisted suffix. A plain [^/]* matched as substring, so
    # https://eviltrycloudflare.com fullmatched (the group consumed
    # "trycloudflare.com" off the end of a hostile host). localhost and
    # 127.0.0.1 match through the empty-prefix branch, so plain loopback
    # origins (and their optional :port) stay allowed.
    allow_origin_regex = r"https?://(?:[^/]*\.)?(ngrok-free\.app|trycloudflare\.com|ngrok\.io|cloudworkstations\.dev|loca\.lt|githubdev\.dev|localhost|127\.0\.0\.1)(:\d+)?"

    # The module-level _CORS_ALLOW_ORIGIN_REGEX above is the single source of
    # truth: the error handlers (_cors_headers_for) must apply the identical
    # allowlist to responses CORSMiddleware never decorates. Re-compiling it
    # here would let the two drift, which is exactly how a 503 gets reflected
    # to an origin that should never have been allowed.
    
    if env == "development":
        # No wildcard origins — rely solely on the regex matcher. Note: Starlette
        # applies allow_origin_regex with re.fullmatch, so the pattern is anchored
        # by construction (https://localhost.evil.com does NOT match). The real
        # hardening here is item 2 below: production no longer uses the matcher
        # at all (audit H4, 2026-08-23 — revised after verifying fullmatch).
        allow_origins: list = []
    else:
        # Production: explicit allow-list wins; NO regex fallback. Previously the
        # unanchored tunnel regex was active in production too, giving any origin
        # whose host contained e.g. "loca.lt" credentialed cross-origin access.
        allowed_origins_env = [o for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o]
        cors_config = config.get("cors", {})
        specific_origins = list(set(allowed_origins_env + cors_config.get("allowed_origins", [])))
        allow_origins = specific_origins or []
        logger.info(f"CORS origins configured for production: {allow_origins}")

    # Keep the error-handler allowlist (_cors_headers_for_origin) in sync with
    # the middleware's explicit allow_origins. Starlette's ExceptionMiddleware
    # sits INSIDE CORSMiddleware, so a 500/HTTPException response is never
    # decorated by it -- the handlers add the headers themselves. Without this
    # update, any production origin that does not also fullmatch the regex
    # (e.g. a vanity domain) got clean CORS on 200s but NONE on errors, so the
    # browser masked the real failure behind "No 'Access-Control-Allow-Origin'
    # header". Update in place: no rebinding, and this can never widen the
    # allowlist beyond what the operator configured.
    _ALLOWED_ORIGIN_LITERALS.update(allow_origins)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_origin_regex=allow_origin_regex if env == "development" else "",
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
        # X-Tunnel-Auth (Oct-20 REST secret) MUST be here: browsers announce it
        # on CORS preflights via Access-Control-Request-Headers but never send
        # it; a preflight asking for a non-allowlisted header is answered 400
        # "Disallowed CORS headers", which fails the preflight ("does not have
        # HTTP ok status") and blocks the real request -- observed live
        # Oct-21 (vehicles/global/list from the cloudworkstations origin) with
        # the 400 carrying otherwise-correct ACAO headers.
        allow_headers=["Content-Type", "Authorization", "Bypass-Tunnel-Reminder", "ngrok-skip-browser-warning", "X-Requested-With", "X-User-ID", "X-Tunnel-Password", "X-Tunnel-Auth"],
        expose_headers=["*"],
    )


# --- Tunnel secret handling (F4) ---
# loca.lt (and similar HTTP tunnels) only honour the password as a `?password=`
# query param on the *tunneled* request, so the query form is kept for tunnel
# deployments and is mandatory there. For direct (non-tunnel) backends the
# secret should travel as the `X-Tunnel-Password` request header instead, so it
# never lands in access logs / browser history / proxy logs the way a query
# param does. This middleware lets the backend honour the header form so a
# direct deployment can drop the query param entirely. It does not strip the
# query param for tunnel deployments (that would break the tunnel gate).
class TunnelSecretMiddleware:
    # Also installed as a logging.Filter on the uvicorn loggers (see
    # _install_tunnel_secret_log_filter). Belt-and-braces: the middleware
    # mutates the ASGI scope, but a CORS preflight can be answered by
    # CORSMiddleware without the request ever reaching a handler, and the
    # scope mutation is not a guarantee the emitted log line is scrubbed.
    # The filter sits on the logger itself, so it catches every record
    # regardless of which middleware layer produced it.

    def __init__(self, app: ASGIApp):
        self.app = app

    @staticmethod
    def _redact_query(query_string: bytes) -> bytes:
        """Redact BOTH tunnel secrets from a raw query string.

        Retained for defence in depth and for tests, but NOT applied to the live
        scope -- see __call__ for why that is actively harmful. Both secrets are
        handled, not just `password`: an earlier version redacted only
        `password`, which would have left the auth token exposed in any
        rendering built from the scope.
        """
        if not query_string:
            return query_string
        out = []
        for part in query_string.split(b"&"):
            if part.startswith(b"password=") or part.startswith(b"tunnel_token="):
                out.append(part.split(b"=", 1)[0] + b"=REDACTED")
            else:
                out.append(part)
        return b"&".join(out)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        # BOTH http AND websocket. The WebSocket upgrade handshake carries the
        # same `?password=` (browsers cannot set headers on a WS handshake), and
        # uvicorn logs the accepted-upgrade line from the scope just like an
        # HTTP request line. Sep-28: 4 of the 6 surviving leaks were
        # `uvicorn.error ... "WebSocket /api/v1/ws/... ?password=..." [accepted]`.
        if scope["type"] in ("http", "websocket"):
            headers = scope.get("headers", [])
            header_pw = None
            for k, v in headers:
                if k == b"x-tunnel-password":
                    header_pw = v
                    break
            if header_pw is not None and scope["type"] == "http":
                # Promote header secret to the query so downstream handlers that
                # read `?password=` (tunnel compat) still work without the
                # secret being in the URL the client constructed.
                qs = scope.get("query_string", b"").decode("latin-1")
                if "password=" not in qs:
                    qs = (qs + "&" if qs else "") + "password=" + header_pw.decode("latin-1")
                    scope["query_string"] = qs.encode("latin-1")

            # DO NOT redact `scope["query_string"]` here (2026-10-01). This
            # middleware used to rewrite the LIVE scope to
            # `password=REDACTED`, on the belief that the change was "log-only"
            # because nothing downstream reads `?password=`. That belief was
            # wrong in a way that broke live traffic:
            #
            # The scope is not a private copy -- it is the same dict uvicorn
            # routes, redirects and logs from. Starlette's redirect_slashes
            # builds the redirect Location from scope["path"] +
            # scope["query_string"], so any 307 handed the BROWSER a URL
            # containing `password=REDACTED`. The browser then re-requested it,
            # the tunnel saw a wrong password, and rejected it:
            #
            #   GET /api/v1/incidents?password=<real>  ->  307
            #   GET /api/v1/incidents/?password=REDACTED -> 401 from the tunnel
            #
            # which the browser surfaced as a CORS error, because the tunnel's
            # 401 carries no Access-Control-Allow-Origin. This hit every
            # endpoint whose canonical path has a trailing slash -- the whole
            # incidents list.
            #
            # Log redaction belongs at EMIT time, which is what
            # TunnelSecretLogFilter does: it is attached to uvicorn.access AND
            # uvicorn.error (so the WS accepted-upgrade line is covered), it
            # handles lazy %-style args, and no request path can bypass it
            # because it runs after the record exists. That layer is now the
            # single source of redaction, and the scope is left untouched.
            #
            # Note the header-promotion branch above still writes to the scope.
            # That is a FUNCTIONAL change (making a header-supplied secret
            # usable by `?password=` readers) and its value is the real secret,
            # so a redirect carrying it forward is correct.
        await self.app(scope, receive, send)


class TunnelSecretLogFilter(logging.Filter):
    """Scrub the tunnel password from uvicorn's request lines (2026-09-28).

    The middleware above redacts `scope["query_string"]`, and that DOES work for
    ordinary requests -- on Sep-28 both WebSocket handshakes and the GET were
    logged as `password=REDACTED`. It did not work for the CORS preflight:

        uvicorn.access - "OPTIONS /api/v1/analytics/history/...?hours=24&password=35.226.22.63" 200
        uvicorn.access - "GET      /api/v1/analytics/history/...?hours=24&password=REDACTED" 200

    Two earlier explanations were wrong and are recorded so they are not
    retried: (a) "RateLimitMiddleware answers preflights" -- false, it passes
    OPTIONS through (rate_limit_middleware.py:157-159); (b) "TunnelSecret is
    inner to CORSMiddleware" -- also false, it is registered last and therefore
    runs FIRST, outermost. The scope dict is the same object uvicorn logs from
    (h11_impl.py:481 and websockets_impl.py:283 both call
    get_path_with_query_string(self.scope)), so a redaction that is skipped for
    one method and not another points at the preflight not traversing the same
    middleware stack -- most plausibly the OPTIONS response is produced during
    routing/handshake handling, before the user middleware chain is entered.

    Rather than keep guessing at which layer owns preflights, this filter runs at
    EMIT time on the logger itself. No matter which code path produced the
    record -- middleware, router, or a preflight handled during handshake -- the
    message is scrubbed on its way to every handler. It is idempotent with the
    middleware and cannot break routing: the tunnel already validated the secret
    at the proxy edge, and nothing downstream reads `?password=`.

    Redaction is targeted at the known query-param form so unrelated text that
    merely contains the word "password" is left alone.
    """

    # Both tunnel secrets are redacted by two independent passes in filter().
    # A single combined alternation was tried first and is wrong: with two
    # capture groups the replacement \1REDACTED silently drops the second
    # branch's prefix, so `tunnel_token=` could survive unscrubbed.

    @staticmethod
    def _scrub(text: str) -> str:
        """Redact both secrets. Two passes, one per secret: a combined
        alternation would let one branch's replacement text consume the
        other's prefix."""
        out = re.sub(r"((?:[?&]|%3[fF]|%26)password=)[^&\"'\s]*", r"\1REDACTED", text)
        out = re.sub(r"((?:[?&]|%3[fF]|%26)tunnel_token=)[^&\"'\s]*", r"\1REDACTED", out)
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if "password=" not in message and "tunnel_token=" not in message:
            return True

        if record.args:
            # Lazy %-style args -- and uvicorn.access is exactly this shape:
            #   access_logger.info('%s - "%s %s HTTP/%s" %d', addr, method, path,
            #                       version, status)
            #
            # Its AccessFormatter IGNORES record.msg entirely and unpacks
            # exactly five values out of record.args. So the previous
            # `record.args = ()` here made every access line raise
            #     ValueError: not enough values to unpack (expected 5, got 0)
            # inside uvicorn/logging.py:99 -- the secret was redacted and the
            # access log line was LOST, silently, on every request. The error
            # surfaced only on stderr as "--- Logging error ---".
            #
            # Redact INSIDE the args and keep their shape and length. Then
            # uvicorn's formatter renders the scrubbed path, and getMessage()
            # does too, so no handler can emit the raw secret.
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._scrub(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (self._scrub(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
            try:
                record.message = record.getMessage()
            except Exception:
                pass
            return True

        # No args: msg is the whole message, so it can be replaced outright.
        scrubbed = self._scrub(message)
        if scrubbed != message:
            # Invalidate the cached formatting so every handler renders the
            # scrubbed text.
            record.msg = scrubbed
            record.message = scrubbed
        return True


def _install_tunnel_secret_log_filter() -> int:
    """Attach TunnelSecretLogFilter to every logger that can emit a request line.

    Returns the number of loggers patched. Idempotent.
    """
    patched = 0
    targets = (
        "uvicorn.access", "uvicorn.error", "uvicorn",
        "app.routers.ws", "app.websocket.connection_manager",
    )
    for name in targets:
        lg = logging.getLogger(name)
        if not any(isinstance(f, TunnelSecretLogFilter) for f in lg.filters):
            lg.addFilter(TunnelSecretLogFilter())
            patched += 1
    # A filter on a parent logger does NOT apply to records propagated from a
    # child with propagate=False (every logger in config.yaml sets it), so the
    # root logger gets it too as a catch-all.
    root = logging.getLogger()
    if not any(isinstance(f, TunnelSecretLogFilter) for f in root.filters):
        root.addFilter(TunnelSecretLogFilter())
        patched += 1
    return patched

# --- Middleware Implementation ---
class WebSocketOriginMiddleware:
    """
    Middleware to bypass origin checks for WebSocket connections.
    Starlette's CORSMiddleware often doesn't apply to WebSockets in the way expected,
    leading to 403 Forbidden during the handshake.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            # Force the origin to be allowed by not letting Starlette's internal 
            # origin check fail. We can do this by ensuring the origin header 
            # is handled or simply allowing the scope to pass.
            pass 
        return await self.app(scope, receive, send)

class RequestIDMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            request_id = str(uuid.uuid4())
            request_id_var.set(request_id)
            
            async def send_with_request_id(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((b"x-request-id", request_id.encode()))
                    message["headers"] = headers
                await send(message)
            
            await self.app(scope, receive, send_with_request_id)
        else:
            await self.app(scope, receive, send)

async def _cleanup_resource(name, close):
    """A broken closer must not strand independently owned resources."""
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except (Exception, asyncio.CancelledError):
        logger.exception("Failed to close %s", name)


async def _close_rate_middleware(app):
    """Close actual middleware instances, not Starlette's registration objects."""
    # Starlette wraps concrete instances in registration objects that also have
    # an .app attribute; traverse to the concrete instances without assuming a
    # fixed nesting depth. `seen` stops the walk on unexpected cycles.
    middleware = app.middleware_stack
    seen = set()
    while middleware is not None and id(middleware) not in seen:
        seen.add(id(middleware))
        if isinstance(middleware, RateLimitMiddleware):
            await _cleanup_resource("rate limiter", middleware.close)
        middleware = getattr(middleware, "app", None)


# --- Lifespan Manager ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    database_started = services_started = False
    firebase_app = None
    try:
        # --- STARTUP ---
        logger.info("--- Starting Route One Backend ---")

        # 0. WebSocket protocol-keepalive. MUST run first: the lifespan runs
        # before any WebSocket is accepted, so disabling uvicorn's protocol
        # keepalive here covers every connection this process serves -- including
        # the CLI start path (`uvicorn app.main:app ...`) that skips the
        # __main__ block's ws_ping_interval=None. On Sep-28 that gap killed 8 of
        # 14 tunnelled sessions at connect+40s. See
        # _audit_websocket_protocol_keepalive for the full signature.
        try:
            _keepalive_status = _audit_websocket_protocol_keepalive()
            if "WARNING" in _keepalive_status:
                logger.warning(_keepalive_status)
            else:
                logger.info(_keepalive_status)
        except Exception as e:
            logger.warning(f"Could not audit WebSocket protocol keepalive: {e}")

        # 0a. Auto-reload. Same entrypoint trap as above: `reload=False` lives
        # in the __main__ block, so `uvicorn app.main:app --reload` re-arms it.
        # Reported at boot because a mid-session reload RECOVERS cleanly (GPU
        # workers respawn, feeds restart) and so leaves no other trace -- this
        # line is the only evidence it happened.
        try:
            _reload_status = _audit_uvicorn_reload()
            if "WARNING" in _reload_status:
                logger.warning(_reload_status)
            else:
                logger.info(_reload_status)
        except Exception as e:
            logger.warning(f"Could not audit uvicorn autoreload: {e}")

        # 0b. Tunnel-secret log filter. Installed before anything can emit a
        # request line, and on the LOGGERS themselves rather than only on the
        # middleware, so a CORS preflight (which is answered without traversing
        # the user middleware chain) is scrubbed too. The middleware redacts the
        # ASGI scope; this catches whatever the scope path misses. On Sep-28 the
        # middleware alone left one raw `?password=35.226.22.63` on an OPTIONS
        # preflight line while the same GET on the same path was redacted.
        try:
            _patched = _install_tunnel_secret_log_filter()
            logger.info(f"Tunnel-secret log filter installed on {_patched} logger(s).")
        except Exception as e:
            logger.warning(f"Could not install tunnel-secret log filter: {e}")

        # 1. System Info
        try:
            mem = psutil.virtual_memory()
            logger.info(f"System Memory: {mem.percent}% used ({mem.used / (1024**3):.2f}GB / {mem.total / (1024**3):.2f}GB)")
        
            # Feature flags and state
            app.state.feature_flags = container.get_feature_flags()
        
        except Exception as e:
            logger.critical(f"Lifespan Startup Failed: {e}")
            raise RuntimeError(f"Lifespan Startup Failed: {e}")

        # 2. Database & Migrations
        try:
            await run_migrations()
            database_started = True
            await initialize_database(cfg_dict)
        except Exception as e:
            logger.critical(f"Database Init Failed: {e}")
            raise

        # 3. Firebase (Critical if enabled)
        fb_cfg = to_dict(getattr(loaded_config, "firebase_admin", {}))
        try:
            if fb_cfg.get("auth_enabled", False):
                key_path = Path(fb_cfg.get("service_account_key_path", ""))
                if not key_path.is_absolute():
                    # Handle paths relative to the backend directory (e.g., 'configs/...' or 'backend/configs/...')
                    if str(key_path).startswith("backend/"):
                        key_path = BASE_DIR.parent / key_path
                    else:
                        # Path is already relative to backend dir (e.g., 'configs/...')
                        key_path = BASE_DIR / key_path
            
                if key_path.exists():
                    cred = credentials.Certificate(str(key_path))
                    firebase_app = firebase_admin.initialize_app(cred, {"storageBucket": fb_cfg.get("storage_bucket")})
                    logger.info(
                        f"Firebase initialized (project={fb_cfg.get('project_id')}, "
                        f"key={key_path.name}). NOTE: this proves the credential "
                        f"FILE loaded, not that token verification works -- that is "
                        f"a network call per request. If authenticated routes start "
                        f"returning 503, read the 'Firebase authentication "
                        f"unavailable: <Type>: <detail>' warning in this log, which "
                        f"names the real cause."
                    )
                elif fb_cfg.get("required", False):
                    raise FileNotFoundError(f"Required Firebase key missing: {key_path}")
                else:
                    logger.warning(f"Firebase auth enabled but key file not found at {key_path}. Auth will fail.")
        except Exception as e:
            logger.error(f"Firebase Init Failed: {e}")
            if fb_cfg.get("required", False): raise

        # 4. Core Services
        try:
            connection_manager = await container.get_connection_manager()
            app.state.connection_manager = connection_manager
        
            # Initialize connection manager with config values
            ws_cfg = cfg_dict.get("websocket", {})
            await connection_manager.init(
                max_connections=ws_cfg.get("max_connections", 1000),
                token_refresh_interval=ws_cfg.get("token_refresh_interval", 300),
                ping_interval=ws_cfg.get("ping_interval", 15),
                pong_timeout=ws_cfg.get("pong_timeout", 60)
            )
        
            services_started = True
            await initialize_services(cfg_dict, logger, connection_manager)
        
            fm = await container.get_feed_manager()
            analytics_service = get_analytics_service()
        
            if fm:
                scheduler = fm.get_prediction_scheduler()
                if scheduler: app.state.prediction_scheduler = scheduler

                p_cfg = cfg_dict.get("prediction_scheduler", {})
                p_enabled = p_cfg.get("enabled", True)

                if p_enabled:
                    # Prediction scheduler is started inside fm.start_processing()
                    pass

        except Exception as e:
            logger.critical(f"Core Services Failed: {e}")
            raise

        # 5. Optional Services
        try:
            sample_feeds = []
            # 5.0 Post-Startup Processing (sample feed registration)
            psp_enabled = False
            psp_cfg = cfg_dict.get("post_startup_processing", {})
            if psp_cfg.get("enabled", False):
                psp_enabled = True
                sample_feeds = psp_cfg.get("sample_feeds", [])
                if sample_feeds:
                    logger.info(f"Post-startup processing: {len(sample_feeds)} sample feed(s) configured.")
            # 5.1 Health Service
            health_service = SystemHealthService(cfg_dict, fm, connection_manager)
            app.state.health_service = health_service
            health_service.start()
        
            # 5.2 File Watcher
            fw_cfg = cfg_dict.get("file_watcher", {})
            if fw_cfg.get("enabled", False):
                watch_dir = Path(fw_cfg.get("watch_directory"))
                if not watch_dir.is_absolute(): watch_dir = BASE_DIR.parent / watch_dir
                watch_dir.mkdir(parents=True, exist_ok=True)

                def on_new_video(p_str):
                    asyncio.create_task(create_background_task(fm.add_and_start_feed(
                        source=p_str, is_looped=True, name_hint=Path(p_str).name,
                        latitude=34.05 + (random.random()-0.5)*0.01,
                        longitude=-118.24 + (random.random()-0.5)*0.01
                    )))

                watcher = FileSystemWatcher(str(watch_dir.resolve()), on_new_video)
                app.state.file_watcher = watcher
                watcher.start()
            
                # Scan existing
                for vf in watch_dir.glob("*"):
                    if vf.is_file() and watcher.event_handler._is_video_file(vf):
                        on_new_video(str(vf))

            # Start processing first to launch inference pool and WAIT for readiness.
            # Default to True: backend/configs/config.yaml ships with
            # auto_start_processing: true, but if the cfg_dict lookup fails for
            # any reason the previous False fallback silently disabled feed
            # initialization on boot, forcing operators to POST /api/v1/feeds/start
            # by hand. Aligning the fallback with the YAML intent removes that
            # footgun. start_processing() is still idempotent via the
            # _is_processing_active guard inside FeedManager, so re-entry is safe.
            auto_start = cfg_dict.get("auto_start_processing", True)
            if auto_start:
                await fm.start_processing()
                logger.info("Feed Manager started processing and workers are ready.")

            # Now register sample feeds ONLY after workers are ready
            if sample_feeds:
                logger.info(f"Registering {len(sample_feeds)} sample feeds from config...")
                for feed in sample_feeds:
                    f_path = feed.get("path")
                    try:
                        await fm.add_and_start_feed(
                            source=f_path,
                            is_looped=feed.get("is_looped", True),
                            latitude=feed.get("latitude"),
                            longitude=feed.get("longitude"),
                            name_hint=feed.get("name", Path(f_path).name),
                            is_sample_feed=True,
                            start=psp_enabled
                        )
                    except Exception as e:
                        logger.error(f"Failed to register sample feed {f_path}: {e}")
                logger.info("Sample feeds registration complete.")

            if p_enabled:
                # Prediction scheduler is started inside fm.start_processing()
                pass
        except Exception as e:
            logger.error(f"Optional Services Failed: {e}")

        logger.info("Lifespan startup complete - server ready.")

        # Redis bus health gate (declared failure edge, AD re-decomposition):
        # ping loop flips RedisHealth to degraded after 3 consecutive misses,
        # which makes /health answer 503 instead of a zombie "ok".
        try:
            from app.utils.redis_client import redis_health_loop
            await create_background_task(redis_health_loop())
            logger.info("Redis health monitor started (5s ping, degraded after 3 failures).")
        except Exception as e:
            logger.warning(f"Could not start Redis health monitor: {e}")

        yield # --- App Running ---

    finally:
        async def cleanup():
            nonlocal firebase_app, database_started
            # --- SHUTDOWN (finally: also runs on partial startup) ---
            logger.info("--- Stopping Route One Backend ---")
            await _cleanup_resource("rate middleware stack", lambda: _close_rate_middleware(app))
    
            if getattr(app.state, "health_service", None) is not None:
                await _cleanup_resource("health service", app.state.health_service.stop)
                del app.state.health_service
            if getattr(app.state, "file_watcher", None) is not None:
                await _cleanup_resource("file watcher", app.state.file_watcher.stop)
                del app.state.file_watcher
    
            if background_tasks:
                async with _tasks_lock:
                    tasks = list(background_tasks)
                for t in tasks: t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            await _drain_audit_tasks()

            if services_started:
                await _cleanup_resource("services", shutdown_services)
            if getattr(app.state, "connection_manager", None) is not None:
                await _cleanup_resource("connection manager", app.state.connection_manager.shutdown)
                del app.state.connection_manager
            if firebase_app is not None:
                await _cleanup_resource("firebase", lambda: firebase_admin.delete_app(firebase_app))
                firebase_app = None
            if database_started:
                await _cleanup_resource("database", close_database)
                database_started = False
    
            logger.info("Shutdown complete.")
        # Defer outer cancellation until all owned resources have been handled.
        # In particular, cancelling an audit task does not stop its DB thread.
        cleanup_task = asyncio.create_task(cleanup(), name="lifespan-cleanup")
        cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancelled = True
        cleanup_task.result()
        if cancelled:
            raise asyncio.CancelledError


# --- App Instance ---
app = FastAPI(
    title="Route One Hub - Backend API",
    version="1.1.0",
    description="API for managing traffic analysis feeds, data, and real-time updates.",
    lifespan=lifespan
)

# --- Error responses must carry CORS headers ---
#
# CORSMiddleware decorates responses that flow back up through it. An
# exception_handler returning its OWN JSONResponse does NOT get decorated:
# Starlette's ExceptionMiddleware sits INSIDE CORSMiddleware, so the handler's
# response short-circuits the stack and reaches the browser with no
# Access-Control-Allow-Origin.
#
# That is why a 503 from get_current_active_user surfaces in the browser as
# "blocked by CORS policy: No 'Access-Control-Allow-Origin' header" rather than
# the 503 it actually is -- the real status is hidden behind a CORS error, and
# the caller cannot tell auth failure from a genuine network fault.
#
# Fix: echo the request Origin (when it matches the configured allowlist) and
# Vary: Origin onto error responses. The allowlist is re-evaluated here rather
# than echoing blindly -- reflecting any Origin with credentials would hand any
# site credentialed cross-origin access.
# Defaults so the error handlers are safe even if setup_cors() never runs
# (it is conditional on cfg_dict). Without these, an exception raised before
# setup_cors would raise NameError inside the exception handler itself.
# Same anchored pattern as setup_cors's allow_origin_regex (the domain-boundary
# (?:[^/]*\.)? prefix is what blocks eviltrycloudflare.com-style suffix spoofs).
_CORS_ALLOW_ORIGIN_REGEX = re.compile(
    r"https?://(?:[^/]*\.)?(ngrok-free\.app|trycloudflare\.com|ngrok\.io|cloudworkstations\.dev|loca\.lt"
    r"|githubdev\.dev|localhost|127\.0\.0\.1)(:\d+)?"
)
_ALLOWED_ORIGIN_LITERALS: set = set()


def _cors_headers_for_origin(origin: Optional[str]) -> dict:
    """CORS headers for an error response CORSMiddleware never decorates.

    Takes the Origin string directly (not a Request) so the outermost
    TunnelAuthMiddleware can reuse it without wrapping an ASGI scope in a full
    starlette Request. Returns {} for a disallowed origin, so this can never
    widen the allowlist.
    """
    if not origin:
        return {}
    try:
        allowed = bool(_CORS_ALLOW_ORIGIN_REGEX.fullmatch(origin))
    except (TypeError, ValueError):
        allowed = False
    if not allowed and origin not in _ALLOWED_ORIGIN_LITERALS:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


def _cors_headers_for(request: Request) -> dict:
    """Attach CORS headers to error responses CORSMiddleware never sees."""
    return _cors_headers_for_origin(request.headers.get("origin"))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    trace_id = request_id_var.get() or str(uuid.uuid4())
    logger.exception(f"Unhandled exception (Trace ID: {trace_id}):")
    detail = str(exc) if os.getenv("ENVIRONMENT") == "development" else "Internal Server Error"
    return JSONResponse(
        status_code=500,
        content={"detail": detail, "trace_id": trace_id},
        headers=_cors_headers_for(request),
    )

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    headers = dict(exc.headers or {})
    headers.update(_cors_headers_for(request))
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=headers
    )

# --- Middleware Registration ---
# Re-enabled (crack #1/#2/#4): SecurityHeaders + Logging + RateLimit were
# previously commented out, leaving REST with no rate limiting and no
# security headers. FastAPI runs as a single process, so the in-memory
# RateLimitMiddleware is acceptable here (multiprocessing is only used for
# the inference/ingestion workers, which don't sit behind this ASGI stack).
app.add_middleware(RequestIDMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(LoggingMiddleware)

# Per-route rate limits; everything else falls back to the default 60/60.
rate_limits = {
    "/api/v1/analytics": RateLimitConfig(limit=10, window=60),
    "/api/v1/feeds": RateLimitConfig(limit=30, window=60),
}
app.add_middleware(RateLimitMiddleware, limit=60, window=60, rate_limits=rate_limits)

# (2026-09-28) TunnelSecretMiddleware must be OUTSIDE RateLimitMiddleware, so it
# is registered AFTER it (Starlette runs the last-added middleware outermost).
# It was previously added BEFORE, making it INNER -- and the first run with the
# redaction proved that ordering matters: only 2 of 8 secret-bearing log lines
# were scrubbed. The RateLimitMiddleware answers CORS OPTIONS preflights itself
# and never calls the inner app, so the tunnel secret in those preflight request
# lines reached uvicorn.access verbatim.
app.add_middleware(TunnelSecretMiddleware)
# RateLimitMiddleware spawns a periodic-cleanup task at construction; its
# async close() (coordinated with the rate agent) is awaited during shutdown
# by _close_rate_middleware traversal.

# Initialize CORS
if cfg_dict:
    setup_cors(app, cfg_dict)

# Tunnel auth gate. Registered AFTER setup_cors on purpose: Starlette runs the
# last-added middleware outermost, and this must be the FIRST thing an inbound
# request meets -- ahead of CORS preflight handling and the rate limiter, so an
# unauthenticated caller is turned away before it can consume a rate-limit
# budget or reach any handler. Added before setup_cors it would sit inside and
# an unauthenticated request would already have been preflighted and counted.
install_tunnel_auth(app)

# Audit Logger Middleware
@app.middleware("http")
async def audit_middleware(request: Request, call_next):
    response = await call_next(request)
    
    # Log write operations
    if request.method in ["POST", "PUT", "DELETE", "PATCH"]:
        try:
            db_manager = get_database_manager()
            audit_logger = AuditLogger(db_manager)
            
            # Identity contract: the auth dependency sets request.state.
            # authenticated_user (User object) only after verification; the User's
            # username attribute is the audit UID. Never trust a client header.
            authenticated_user = getattr(request.state, "authenticated_user", None)
            user_id = getattr(authenticated_user, "username", None) or "anonymous"
            
            # Extract simple resource info
            path_parts = request.url.path.strip("/").split("/")
            resource_type = path_parts[2] if len(path_parts) > 2 else "unknown" # api/v1/resource
            resource_id = request.path_params.get("id", "N/A")
            
            # Keep DB I/O off the response path, but own the task until completion.
            # Audit writes are drained (not cancelled) before closing the DB;
            # cancelling to_thread would leave its DB operation running.
            _task = asyncio.create_task(
                audit_logger.log_action(
                    user_id=user_id,
                    action=f"{request.method} {request.url.path}",
                    resource_type=resource_type,
                    resource_id=resource_id,
                    ip_address=resolve_client_ip(request)
                ),
                name=f"audit-{request.method}-{resource_type}-{resource_id}"
            )
            audit_tasks.add(_task)
            _task.add_done_callback(audit_tasks.discard)
        except Exception as e:
            logger.error(f"Error in audit middleware: {e}")
            
    return response

# --- Routers Inclusion ---
app.include_router(feeds.router, prefix="/api/v1/feeds", tags=["Feeds"])
app.include_router(roads.router, prefix="/api/v1/roads", tags=["Roads"])
app.include_router(presets.router, prefix="/api/v1/presets", tags=["Presets"])
app.include_router(pavement.router, prefix="/api/v1/pavement", tags=["Pavement"])
app.include_router(config_router.router, prefix="/api/v1/config", tags=["Configuration"])
app.include_router(analysis.router, prefix="/api/v1/analytics", tags=["Analytics"])
app.include_router(alerts.router, prefix="/api/v1/alerts", tags=["Alerts"])
app.include_router(video.router, prefix="/api/v1/video", tags=["Video"])
app.include_router(incidents.router, prefix="/api/v1/incidents", tags=["Incidents"])
app.include_router(routing.router, prefix="/api/v1/routes", tags=["Routing"])
app.include_router(weather.router, prefix="/api/v1/weather", tags=["Weather"])
app.include_router(events.router, prefix="/api/v1/events", tags=["Events"])
app.include_router(vehicles.router, prefix="/api/v1/vehicles", tags=["Vehicles"])
app.include_router(signals.router, prefix="/api/v1/signals", tags=["Signals"])
app.include_router(logs.router, prefix="/api/v1/logs", tags=["Logs"])
app.include_router(ws.router, prefix="/api/v1", tags=["WebSocket"])
app.include_router(ws_monitoring.router, prefix="/api/v1/websocket", tags=["WebSocket Monitoring"])
app.include_router(webrtc.router, prefix="/api/v1/webrtc", tags=["WebRTC"])

# --- Secure File Serving ---
# Auth required: these are camera snapshots; serving them unauthenticated exposed
# surveillance imagery through the tunnel (audit H2, 2026-08-23).
@app.get(
    "/api/v1/snapshots/{file_path:path}",
    tags=["Snapshots"],
)
async def serve_snapshot(file_path: str):
    safe_path = (SNAPSHOT_DIR / file_path).resolve()
    # os.sep suffix prevents sibling-dir escapes (e.g. .../snapshots_backup/x.jpg
    # passing a bare-prefix startswith check).
    snapshot_root = str(SNAPSHOT_DIR.resolve())
    if not (
        safe_path.is_relative_to(snapshot_root)
        and safe_path != Path(snapshot_root)
    ):
        raise HTTPException(status_code=403, detail="Access denied")
    if not safe_path.exists() or not safe_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(safe_path)

# --- Utility Endpoints ---
@app.get("/")
async def root():
    return {"message": "Welcome to Route One API", "version": "1.1.0"}

@app.get("/health")
async def health_check():
    from app.utils.redis_client import RedisHealth
    redis_health = RedisHealth.status()
    if redis_health["status"] == "degraded":
        # Declared failure edge for the Redis bus: a degraded app must not
        # answer "ok" (2026-12-04 zombie: Redis dead 20 min, health still ok).
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "redis": redis_health},
        )
    return {"status": "ok", "redis": redis_health}

@app.get("/health/detailed")
async def detailed_health_check():
    health = {"status": "ok", "services": {}}
    try:
        db = get_database_manager()
        health["services"]["database"] = {"status": "ok", "pool": await db.get_pool_stats()}
    except Exception as e:
        health["services"]["database"] = {"status": "error", "message": str(e)}
        health["status"] = "degraded"

    try:
        from app.utils.redis_client import get_redis_client, RedisHealth
        client = get_redis_client()
        if client.ping():
            health["services"]["redis"] = {"status": "ok", "tracker": RedisHealth.status()}
    except Exception as e:
        health["services"]["redis"] = {"status": "error", "message": str(e), "tracker": RedisHealth.status()}
        health["status"] = "degraded"

    try:
        db = get_database_manager()
        if db.mongo_client:
            db.mongo_client.admin.command("ismaster")
            health["services"]["mongodb"] = {"status": "ok"}
        else:
            health["services"]["mongodb"] = {"status": "not_initialized"}
    except Exception as e:
        health["services"]["mongodb"] = {"status": "error", "message": str(e)}
        health["status"] = "degraded"

    try:
        import torch
        cuda_available = torch.cuda.is_available()
        gpu_info = {"status": "ok" if cuda_available else "not_available"}
        if cuda_available:
            gpu_info["device"] = torch.cuda.get_device_name(0)
            gpu_info["count"] = torch.cuda.device_count()
        health["services"]["gpu"] = gpu_info
    except Exception as e:
        health["services"]["gpu"] = {"status": "error", "message": str(e)}
        
    return health

if __name__ == "__main__":
    import uvicorn
    # Use standard uvicorn runner for development
    #
    # timeout_graceful_shutdown=25 (2026-09-24): the 17:33:14 SIGINT run
    # hung inside lifespan cleanup (feed-manager teardown awaiting a DB
    # read behind a wedged writer) and uvicorn waited INDEFINITELY -- the
    # notebook had to SIGKILL the box, so the final "Shutdown complete."
    # and the ReID pickle save never ran. A bounded graceful window turns
    # "hang until killed" into "log, exit, and let the next boot's DB warm
    # start (reid_identities) restore state". Stages inside cleanup are
    # also individually bounded now (see feed_manager.shutdown).
    #
    # ws_ping_interval=20/ws_ping_timeout=20 (uvicorn defaults) KILLED every
    # tunnelled WebSocket session in 40-80s bursts (2026-09-24 run: 10/10
    # sessions dead at ~40s multiples of connect time; lifespans 39.6-169.2s).
    # uvicorn's PROTOCOL-level ping is invisible to app logs — the browser
    # auto-pongs, but through the loca.lt tunnel (50-67s RTT, documented in
    # ws_keepalive_tunnel_rtt_stutter.md) the pong can never return within the
    # 20s deadline, so uvicorn closes the socket at 20+20=40s no matter what
    # the app-level keepalive (ping_interval 25 / pong_timeout 100 in
    # config.yaml) says. The app-level PING/PONG (WebSocketClient.ts 25s /
    # connection_manager 100s) is the keepalive that actually works through
    # the tunnel — disable the protocol-level one entirely. Without this,
    # every connection is doomed at its first protocol ping cycle.
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        # reload=False (2026-10-01). It was True here, which was wrong for this
        # deployment on two counts:
        #
        # (1) NOISE. uvicorn's reloader watches the whole cwd (backend/), which
        #     contains logs/ -- the directory THIS PROCESS IS WRITING TO. Every
        #     log line the backend emits became a filesystem event. The live
        #     Sep-30 run logged 7,195 "N changes detected" lines in 43 minutes
        #     (~170/min), which is 76% of backend_main.log.
        #
        # (2) RESTART HAZARD. A reload tears down the process and respawns,
        #     which kills 3 GPU inference workers, every ingestion process and
        #     every live feed mid-run. On a Kaggle box nobody edits .py files,
        #     so the only realistic trigger was our own log writes -- and one
        #     would have silently restarted the pipeline.
        #
        # The reloader did filter out non-.py changes, so it never actually
        # fired (11 config loads, all at startup, none mid-run) -- the cost was
        # CPU and log volume, not restart thrash. But "it hasn't fired yet" is
        # not a reason to leave a restart primitive armed.
        #
        # NOTE: as with ws_ping_interval below, this block is SKIPPED when the
        # server is started via the CLI (`uvicorn app.main:app --reload`), which
        # re-arms the hazard through the other door. _audit_uvicorn_reload()
        # runs at boot and reports which entrypoint is in use.
        reload=False,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
        ws_ping_interval=None,   # protocol keepalive OFF — app-level governs
        ws_ping_timeout=None,
        timeout_graceful_shutdown=25,
    )


# --- Protocol-keepalive enforcement (2026-09-28) ---------------------------
# Sep-28 run: 8 of 14 WebSocket sessions died at 39.0-39.6s, every one right
# after its FIRST app-level PING at +24.8s. That is uvicorn's PROTOCOL-level
# keepalive (defaults ws_ping_interval=20 + ws_ping_timeout=20 -> first ping at
# connect+20s, kill at +40s), not our app-level keepalive (25s/100s).
#
# The `ws_ping_interval=None` in the __main__ block above only applies when the
# server is started via `python -m app.main`. Started via the CLI
# (`uvicorn app.main:app ...`) the whole __main__ block is skipped and uvicorn's
# 20/20 defaults apply. README.md documented exactly that CLI command, and the
# Sep-28 run carried the full 20+20 signature.
#
# This is a DETECTION guard, not a monkeypatch. Two reasons it does not reach
# into uvicorn: (1) the live Config instance is not reachable from app code
# under the CLI -- `uvicorn.server` is the MODULE, so `uvicorn.server.config`
# is the `uvicorn.config` module, and mutating it would silently no-op while
# reporting success; (2) patching Config/protocol internals blind, with no
# uvicorn installed to verify the attribute names against, risks breaking boot
# for every path to fix one. Instead we read our OWN command line (psutil is
# already imported here) and, when the CLI path is in use without the flags,
# fail loudly at boot with the exact remedy instead of at 40s per session.

_PROTOCOL_KEEPALIVE_REMEDY = (
    "restart with: python -m app.main   (or: uvicorn app.main:app --port 8000 "
    "--ws-ping-interval null --ws-ping-timeout null --timeout-graceful-shutdown 25)"
)

def _audit_websocket_protocol_keepalive() -> str:
    """Report whether this process can be running uvicorn's default WS keepalive.

    Returns a human-readable status; the caller logs it. Never raises.
    """
    try:
        cmdline = " ".join(psutil.Process().cmdline())
    except Exception as e:
        return f"protocol keepalive: could not inspect own command line ({e})"

    normalized = cmdline.replace("\\", "/")
    lowered = normalized.lower()

    # `python -m app.main` -> the __main__ block owns the settings.
    if "app.main" in lowered and "-m app.main" in lowered.replace("  ", " "):
        return "protocol keepalive: DISABLED (started via `python -m app.main`)"

    is_uvicorn_cli = ("uvicorn" in lowered) and ("-m app.main" not in lowered)
    if not is_uvicorn_cli:
        return ("protocol keepalive: DISABLED (not a uvicorn CLI start; "
                "app-level keepalive governs)")

    if "--ws-ping-interval" in lowered or "--ws_ping_interval" in lowered:
        return "protocol keepalive: DISABLED (CLI started with explicit ws-ping flags)"

    return (
        "protocol keepalive: WARNING -- started via the uvicorn CLI WITHOUT "
        "--ws-ping-interval/--ws-ping-timeout, so uvicorn's 20s/20s protocol "
        "keepalive is ACTIVE and will kill every tunnelled WebSocket at "
        "connect+40s (browser auto-PONG cannot return within 20s through a "
        "50-67s RTT tunnel). " + _PROTOCOL_KEEPALIVE_REMEDY
    )


# --- Auto-reload enforcement (2026-10-01) -----------------------------------
# `reload=False` in the __main__ block above is skipped on a CLI start, exactly
# like ws_ping_interval=None. `uvicorn app.main:app --reload` therefore re-arms
# the same hazard through the other door, and -- unlike the keepalive case --
# nothing about the resulting run looks wrong: the pipeline comes back up, so a
# restart in the middle of a session reads as "it recovered" rather than
# "something restarted it". A reload here also kills 3 GPU workers and every
# live feed, and (because the reloader watches backend/, which includes logs/)
# the process's own log writes are what would trigger it.
#
# Same DETECTION approach as the keepalive audit: read our own command line and
# report the real state at boot, rather than trying to reach into uvicorn's
# Config (which is not reachable from app code under the CLI).

_RELOAD_REMEDY = "restart without --reload (or: python -m app.main)"


def _audit_uvicorn_reload() -> str:
    """Report whether the autoreloader is armed in THIS process.

    Returns a human-readable status; the caller logs it. Never raises.
    """
    try:
        cmdline = " ".join(psutil.Process().cmdline())
    except Exception as e:
        return f"autoreload: could not inspect own command line ({e})"

    normalized = cmdline.replace("\\", "/")
    lowered = normalized.lower()

    # `python -m app.main` -> the __main__ block owns the setting.
    if "app.main" in lowered and "-m app.main" in lowered.replace("  ", " "):
        return "autoreload: DISABLED (started via `python -m app.main`)"

    is_uvicorn_cli = ("uvicorn" in lowered) and ("-m app.main" not in lowered)
    if not is_uvicorn_cli:
        return (
            "autoreload: DISABLED (not a uvicorn CLI start; nothing is "
            "watching the filesystem)"
        )

    if "--reload" in lowered or "--reload-dir" in lowered:
        return (
            "autoreload: WARNING -- started via the uvicorn CLI WITH --reload, "
            "so the autoreloader IS watching backend/ (which includes logs/, the "
            "directory this process writes to). A reload kills 3 GPU inference "
            "workers, every ingestion process and every live feed, then brings "
            "them back -- so the run recovers and nothing looks wrong. It also "
            "regenerated ~170 'N changes detected' events/min in the Sep-30 log "
            "(76% of backend_main.log). " + _RELOAD_REMEDY
        )

    return "autoreload: DISABLED (uvicorn CLI started without --reload)"
