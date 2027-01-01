import json
import logging
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv


APP_DIR = Path(__file__).resolve().parent
API_DIR = APP_DIR.parent
REPO_ROOT = API_DIR.parent.parent

load_dotenv(REPO_ROOT / ".env")
load_dotenv(REPO_ROOT / ".env.local", override=True)
load_dotenv(API_DIR / ".env", override=True)
load_dotenv(API_DIR / ".env.local", override=True)


def _without_user_data(event: dict, _hint: object) -> dict:
    """What Sentry may see of a request: not the address typed, nor the admin key's header."""
    if request := event.get("request"):
        event["request"] = {k: request[k] for k in ("method", "url") if k in request}
    return event


def _start_sentry(dsn: str) -> None:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.httpx import HttpxIntegration
        from sentry_sdk.integrations.modules import ModulesIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        sentry_sdk.init(
            dsn=dsn,
            integrations=[StarletteIntegration(), FastApiIntegration()],
            auto_enabling_integrations=False,  # one for each library installed; some record prompts
            # Google takes its key in the URL, which the first records. The second reads the
            # details of every installed package while the first failing request waits.
            disabled_integrations=[HttpxIntegration(), ModulesIntegration()],
            traces_sample_rate=0.1,
            send_default_pii=False,
            # Addresses and project descriptions, and keys held in variables, stay here.
            max_request_body_size="never",
            include_local_variables=False,
            before_send=_without_user_data,
            before_send_transaction=_without_user_data,
        )
    except Exception as exc:  # noqa: BLE001 - a mistyped DSN must not keep the API down
        logging.getLogger("zoning_agent.api").error("Sentry did not start (%s); errors are not reported", type(exc).__name__)


# The web app's DSN once arrived with a byte order mark, which Sentry refuses.
if _sentry_dsn := os.getenv("SENTRY_DSN", "").strip("\ufeff\"' \r\n\t"):
    _start_sentry(_sentry_dsn)

from app.routers.api import router as api_router
from app.auth import authenticate_request, get_request_auth, set_request_auth
from app.settings import ConfigurationError, get_settings
from app.startup import liveness_health, prepare_source_index_for_startup, readiness_health


PUBLIC_API_PATHS = {"/api/v1/jurisdictions/coverage", "/api/v1/billing/webhook"}
THROTTLED_PUBLIC_PATHS = {"/api/v1/address/suggest", "/api/v1/jurisdictions/coverage"}
logger = logging.getLogger("zoning_agent.api")
# This logger only: at INFO, httpx writes whole URLs, and Google's carry the API key.
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())
_throttle_windows: dict[str, deque[float]] = defaultdict(deque)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    prepare_source_index_for_startup()
    yield


app = FastAPI(title="Zoning Review API", version="0.1.0", lifespan=lifespan)

_settings_for_cors = get_settings()
if "*" in _settings_for_cors.cors_allow_origins:
    _allow_origins = ["*"]
    _allow_credentials = False
elif _settings_for_cors.cors_allow_origins:
    _allow_origins = list(_settings_for_cors.cors_allow_origins)
    _allow_credentials = True
else:
    _allow_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]
    _allow_credentials = True


@app.middleware("http")
async def enforce_api_auth(request: Request, call_next):
    try:
        settings = get_settings()
    except ConfigurationError as exc:
        _log_event("config.invalid", request, status_code=503, detail=str(exc))
        return JSONResponse(
            status_code=503,
            content={"detail": "Server configuration is invalid."},
        )

    if (
        settings.auth_required
        and request.url.path.startswith("/api/v1/")
        and request.url.path not in PUBLIC_API_PATHS
        and request.method != "OPTIONS"
    ):
        try:
            # In a thread: it reads the database and can fetch keys, and here it would hold up every request.
            auth = await run_in_threadpool(authenticate_request, request, settings)
        except HTTPException as exc:
            _log_event("auth.rejected", request, status_code=exc.status_code)
            throttle_response = _throttle_response(request, scope="auth-failure", limit=60)
            if throttle_response:
                return throttle_response
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
            )
        if auth:
            _log_event("auth.accepted", request, status_code=200, role=auth.role)
            set_request_auth(request, auth)
        else:
            _log_event("auth.missing", request, status_code=401)
            throttle_response = _throttle_response(request, scope="auth-failure", limit=60)
            if throttle_response:
                return throttle_response
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication required."},
            )

    # After sign-in, so that the limit follows the account and not a header the caller can change.
    if request.url.path in THROTTLED_PUBLIC_PATHS and request.method != "OPTIONS":
        throttle_response = _throttle_response(request, scope=request.url.path, limit=120)
        if throttle_response:
            return throttle_response

    # Burst-limit the expensive LLM endpoints (per user, or per IP without sign-in). Daily per-user caps still apply downstream.
    # ponytail: in-memory per-instance window; fine at 1 Render instance. If we scale
    # horizontally, move the window to Postgres/Redis.
    p = request.url.path
    if request.method == "POST" and (
        p == "/api/v1/projects/intake" or (p.startswith("/api/v1/projects/") and p.endswith("/analyze"))
    ):
        burst_response = _throttle_response(request, scope="llm-endpoint", limit=settings.burst_llm_limit_per_min)
        if burst_response:
            return burst_response

    return await call_next(request)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


@app.middleware("http")
async def add_request_id_and_log(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID", "").strip() or uuid4().hex
    request.state.request_id = request_id
    started_at = time.perf_counter()
    status_code = 500
    response = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception:
        # Answered here, inside the CORS layer; further out, the browser would only see "Failed to fetch".
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        response = JSONResponse(status_code=500, content={"detail": "Something went wrong on our side. Please try again."})
        return response
    finally:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        _log_event(
            "request.completed",
            request,
            status_code=status_code,
            duration_ms=duration_ms,
        )
        if response is not None:
            response.headers["X-Request-ID"] = request_id


# CORSMiddleware is added last so it becomes the outermost middleware in the
# Starlette stack (last add_middleware call = outermost wrapper). This ensures
# CORS headers are present on ALL responses, including early-exit 401/503
# responses from enforce_api_auth that bypass inner middleware layers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_origin_regex=_settings_for_cors.cors_allow_origin_regex or None,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Admin-Access-Key", "X-Request-ID"],
)


@app.get("/health")
def render_health() -> dict[str, object]:
    return liveness_health()


@app.get("/ready")
def render_ready() -> dict[str, object]:
    return readiness_health()


app.include_router(api_router)


def _client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def _throttle_response(request: Request, *, scope: str, limit: int, window_seconds: int = 60):
    now = time.monotonic()
    if len(_throttle_windows) > 5000:  # anyone can send any X-Forwarded-For, and each one is kept
        for stale in [k for k, w in _throttle_windows.items() if not w or now - w[-1] > window_seconds]:
            del _throttle_windows[stale]
    # The account when there is one: the address comes from a header the caller can change.
    key = f"{scope}:{get_request_auth(request).user_id or _client_ip(request)}"
    window = _throttle_windows[key]
    while window and now - window[0] > window_seconds:
        window.popleft()
    if len(window) >= limit:
        _log_event("request.throttled", request, status_code=429, scope=scope)
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many requests. Please wait and try again."},
        )
    window.append(now)
    return None


def _log_event(event: str, request: Request, *, status_code: int, **details) -> None:
    payload = {
        "event": event,
        "request_id": getattr(request.state, "request_id", None),
        "method": request.method,
        "path": request.url.path,
        "status_code": status_code,
        **details,
    }
    logger.info(json.dumps(payload, sort_keys=True))
