"""
API Gateway for PDF to EPUB Converter
Routes requests to appropriate microservices
Handles authentication, routing, and CORS
"""

import os
import sys
import logging
import asyncio
import time
from typing import Optional, Dict, Any, Tuple
import httpx
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request, Response, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse
import jwt

# Add shared directory to path
sys.path.append(os.path.join(os.path.dirname(__file__), "../.."))
from shared.config import GatewayServiceSettings
from shared.models import ErrorResponse, HealthCheck

# Initialize settings
settings = GatewayServiceSettings()

# Configure logging
logging.basicConfig(level=settings.LOG_LEVEL)
logger = logging.getLogger(__name__)

# Initialize FastAPI app
app = FastAPI(
    title="PDF to EPUB Converter - API Gateway",
    description="API Gateway for microservices routing",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Security
security = HTTPBearer(auto_error=False)

# Service URLs
SERVICES = {
    "auth": settings.AUTH_SERVICE_URL,
    "converter": settings.CONVERTER_SERVICE_URL,
    "library": settings.LIBRARY_SERVICE_URL
}

# HTTP client for inter-service communication.
# A named agent instead of httpx's default. Health probes use this header.
# Proxied calls keep the caller's User-Agent when one was sent.
http_client = httpx.AsyncClient(
    timeout=settings.TIMEOUT,
    headers={"User-Agent": "pdf-converter-gateway"},
)
RENDER_WAKE_RETRY_ATTEMPTS = int(os.getenv("RENDER_WAKE_RETRY_ATTEMPTS", "30"))
RENDER_WAKE_RETRY_DELAY_SECONDS = float(os.getenv("RENDER_WAKE_RETRY_DELAY_SECONDS", "6"))


def is_hibernate_rate_limited(response: httpx.Response) -> bool:
    """True when Render rejects requests while a sleeping service wakes up."""
    if response.status_code != 429:
        return False
    routing = response.headers.get("x-render-routing", "")
    return "hibernate-rate-limited" in routing.lower()


async def send_with_render_retry(
    service_name: str,
    method: str,
    target_url: str,
    request_timeout: float,
    **kwargs: Any,
) -> httpx.Response:
    """Retry requests when Render returns hibernate-rate-limited 429."""
    response: Optional[httpx.Response] = None
    for attempt in range(1, RENDER_WAKE_RETRY_ATTEMPTS + 1):
        response = await http_client.request(
            method,
            target_url,
            timeout=request_timeout,
            **kwargs,
        )
        if not is_hibernate_rate_limited(response):
            return response

        if attempt == RENDER_WAKE_RETRY_ATTEMPTS:
            logger.error(
                "Service %s stayed hibernate-rate-limited after %s attempts",
                service_name,
                RENDER_WAKE_RETRY_ATTEMPTS,
            )
            return response

        logger.warning(
            "Service %s is waking up (attempt %s/%s), retrying in %.1fs",
            service_name,
            attempt,
            RENDER_WAKE_RETRY_ATTEMPTS,
            RENDER_WAKE_RETRY_DELAY_SECONDS,
        )
        await asyncio.sleep(RENDER_WAKE_RETRY_DELAY_SECONDS)

    return response  # Unreachable, kept for type safety.


# Headers Cloudflare adds on the way into the gateway. Forwarding them to
# another onrender.com host makes that host's Cloudflare see a request that
# claims it already passed Cloudflare, coming from a new address. It answers
# with a managed challenge: HTTP 429, cf-mitigated: challenge, and the
# "Just a moment..." HTML page. The app never sees the request.
_EDGE_HEADERS = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-connection",
    "cf-ray",
    "cf-connecting-ip",
    "cf-ipcountry",
    "cf-visitor",
    "cf-ew-via",
    "cdn-loop",
    "true-client-ip",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "forwarded",
    "x-real-ip",
    # Replaced below from the verified JWT, never from the client.
    "x-user-id",
    "x-user-email",
}


def outbound_headers(incoming) -> Dict[str, str]:
    """Copy caller headers that are safe to send to the next service."""
    headers = {
        key: value
        for key, value in incoming.items()
        if key.lower() not in _EDGE_HEADERS
    }
    if not any(key.lower() == "user-agent" for key in headers):
        headers["User-Agent"] = "pdf-converter-gateway"
    return headers


# Utility Functions
def verify_jwt_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify JWT token"""
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired"
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )

async def get_current_user_optional(credentials: HTTPAuthorizationCredentials = Depends(security)) -> Optional[Dict[str, Any]]:
    """Get current user from JWT token (optional)"""
    if not credentials:
        return None
    
    try:
        payload = verify_jwt_token(credentials.credentials)
        return payload
    except HTTPException:
        return None

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> Dict[str, Any]:
    """Get current user from JWT token (required)"""
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header required"
        )
    
    payload = verify_jwt_token(credentials.credentials)
    return payload

async def forward_request(
    service_name: str,
    path: str,
    request: Request,
    user: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None
) -> Response:
    """Forward request to microservice"""
    service_url = SERVICES.get(service_name)
    if not service_url:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service {service_name} not found"
        )
    
    # A trailing slash on the env URL would turn "/health" into "//health".
    service_url = normalize_service_base_url(service_url)
    target_url = f"{service_url}{path}"
    
    # Drop Cloudflare's edge headers. See outbound_headers.
    headers = outbound_headers(request.headers)

    # Add user context if available
    if user:
        headers["X-User-ID"] = user["user_id"]
        headers["X-User-Email"] = user["email"]

    request_timeout = timeout or settings.TIMEOUT
    
    try:
        # Forward the request
        if request.method == "GET":
            response = await send_with_render_retry(
                service_name=service_name,
                method="GET",
                target_url=target_url,
                request_timeout=request_timeout,
                headers=headers,
                params=request.query_params,
            )
        elif request.method == "POST":
            if request.headers.get("content-type", "").startswith("multipart/form-data"):
                # Handle file uploads
                form_data = await request.form()
                files = {}
                data = {}
                
                for key, value in form_data.items():
                    if hasattr(value, 'read'):  # File upload
                        # Keep PDF uploads as application/pdf. Some browsers send octet-stream.
                        content_type = value.content_type
                        if value.filename and str(value.filename).lower().endswith('.pdf'):
                            content_type = 'application/pdf'
                        files[key] = (value.filename, await value.read(), content_type)
                    else:
                        data[key] = value
                
                # Drop the original body headers. httpx builds a new multipart body.
                response = await send_with_render_retry(
                    service_name=service_name,
                    method="POST",
                    target_url=target_url,
                    request_timeout=request_timeout,
                    headers={
                        k: v for k, v in headers.items()
                        if k.lower() not in ("content-type", "content-length")
                    },
                    files=files,
                    data=data,
                    # Keep ?output=excel when the file is sent as multipart.
                    params=request.query_params,
                )
            else:
                # Handle JSON/other content
                body = await request.body()
                response = await send_with_render_retry(
                    service_name=service_name,
                    method="POST",
                    target_url=target_url,
                    request_timeout=request_timeout,
                    headers=headers,
                    content=body,
                )
        elif request.method == "PUT":
            body = await request.body()
            response = await send_with_render_retry(
                service_name=service_name,
                method="PUT",
                target_url=target_url,
                request_timeout=request_timeout,
                headers=headers,
                content=body,
            )
        elif request.method == "DELETE":
            response = await send_with_render_retry(
                service_name=service_name,
                method="DELETE",
                target_url=target_url,
                request_timeout=request_timeout,
                headers=headers,
                params=request.query_params,
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
                detail=f"Method {request.method} not allowed"
            )
        
        # Return response
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.headers.get("content-type")
        )
        
    except httpx.TimeoutException:
        logger.error(f"Timeout forwarding request to {service_name}")
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"Service {service_name} timeout"
        )
    except httpx.RequestError as e:
        logger.error(f"Error forwarding request to {service_name}: {e}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Service {service_name} unavailable"
        )

# One slow dependency must not hold the whole gateway health response open.
HEALTH_PROBE_TIMEOUT = 5.0
# A normal result can be reused briefly. Render may call /health every few
# seconds; this stops that from becoming a downstream call every time.
HEALTH_PROBE_CACHE_SECONDS = 20.0
# A 429 is different. Render's hibernate-rate-limited penalty stays on the
# gateway's address for several minutes, not 90 seconds. On 2026-11-22 a
# probe at 07:19 UTC was still 429 at 07:21, so the 90s retry asked again
# inside the penalty and armed another wait. Three minutes is long enough
# for that penalty to end before the single retry. Applies to every service.
RATE_LIMIT_PROBE_BACKOFF_SECONDS = 180.0
# Scan's free-tier cold start was about 21s on 2026-12-05. The converter
# probe may wait this long in the background. /health itself still returns
# within HEALTH_PROBE_BUDGET_SECONDS and reports waking until it finishes.
CONVERTER_PROBE_TIMEOUT = 35.0
# /health must stay fast. Render probes `/`, not `/health`, but a long wait
# still makes monitors time out. Probes run together and this request does
# not wait longer than this.
HEALTH_PROBE_BUDGET_SECONDS = 4.0
# base URL -> (monotonic time, probe result)
_health_probe_cache: Dict[str, Tuple[float, str]] = {}
# base URL -> in-flight probe. Callers share it so they do not stampede.
_health_probe_inflight: Dict[str, "asyncio.Task[str]"] = {}
_health_probe_lock = asyncio.Lock()


def normalize_service_base_url(service_url: str) -> str:
    """Drop whitespace and a trailing slash before appending a path.

    ``CONVERTER_SERVICE_URL`` is sometimes saved with a trailing slash.
    ``{url}/health`` would then request ``//health``, which is a different
    path and can 404 even when the service is up.
    """
    return (service_url or "").strip().rstrip("/")


def describe_probe_http(path: str, response: httpx.Response) -> str:
    """One failed attempt, plus the header that says who produced a 429.

    ``x-render-routing: hibernate-rate-limited`` is Render's edge while a
    free instance is waking up. That response never reaches the app, so it
    has no ``x-render-origin-server``. A 429 from our own code (the public
    conversion cap) does reach uvicorn and sets that header. The cap is not
    applied to ``/`` or ``/health``.
    """
    text = f"GET {path} HTTP {response.status_code}"
    routing = (response.headers.get("x-render-routing") or "").strip()
    if routing:
        return f"{text} {routing}"
    if response.headers.get("x-render-origin-server"):
        return f"{text} from-app"
    return text


def clear_health_probe_cache() -> None:
    """Drop cached probes. Tests call this so one case cannot satisfy the next."""
    _health_probe_cache.clear()
    _health_probe_inflight.clear()


def probe_cache_ttl(result: str) -> float:
    """Seconds to wait before probing this result again.

    Any HTTP 429 uses the long backoff. That covers Render's
    ``hibernate-rate-limited`` response and a later 429 from Cloudflare that
    no longer carries the routing header. Other results use the short cache.
    """
    if "HTTP 429" in result:
        return RATE_LIMIT_PROBE_BACKOFF_SECONDS
    return HEALTH_PROBE_CACHE_SECONDS


def _cached_probe_result(base: str) -> Optional[str]:
    cached = _health_probe_cache.get(base)
    if not cached:
        return None
    probed_at, result = cached
    if time.monotonic() - probed_at >= probe_cache_ttl(result):
        return None
    return result


# pdf-epub-scan serves GET / and does not implement GET /health.
DEFAULT_PROBE_PATHS = ("/health", "/")
CONVERTER_PROBE_PATHS = ("/",)


def probe_paths_for(service_name: str) -> tuple:
    """Paths to try, in order. The converter is scan, so it is only ``/``."""
    if service_name == "converter":
        return CONVERTER_PROBE_PATHS
    return DEFAULT_PROBE_PATHS


def probe_timeout_for(service_name: str) -> float:
    """Scan needs a long probe so a free-tier cold start can finish."""
    if service_name == "converter":
        return CONVERTER_PROBE_TIMEOUT
    return HEALTH_PROBE_TIMEOUT


_CONVERTER_WAKE_MARKERS = (
    "ReadTimeout",
    "WriteTimeout",
    "ConnectTimeout",
    "PoolTimeout",
    "TimeoutException",
    "ConnectError",
    "ProbeTimeout",
    "ProbeInProgress",
)


def is_waking_result(result: str) -> bool:
    """True when a converter probe looks like a free-tier cold start."""
    if not result or result == "healthy":
        return False
    if result.startswith("waking"):
        return True
    if "HTTP 429" in result:
        return True
    return any(marker in result for marker in _CONVERTER_WAKE_MARKERS)


def as_waking(result: str) -> str:
    """Keep the diagnostic suffix, but use the waking prefix."""
    if result == "healthy" or result.startswith("waking"):
        return result
    for prefix in ("unhealthy:", "unavailable:"):
        if result.startswith(prefix):
            return "waking:" + result[len(prefix):]
    return f"waking:{result}"


def classify_converter_probe(result: str) -> str:
    """Map scan cold-start failures to waking; leave real failures as-is."""
    if result == "healthy":
        return result
    if is_waking_result(result):
        return as_waking(result)
    return result


def overall_health_status(service_status: Dict[str, str]) -> str:
    """``healthy``, ``waking`` while scan is coming up, or ``degraded``."""
    values = list(service_status.values())
    if all(status == "healthy" for status in values):
        return "healthy"
    if all(status == "healthy" or status.startswith("waking") for status in values):
        return "waking"
    return "degraded"


async def probe_service(
    service_url: str,
    client: Optional[httpx.AsyncClient] = None,
    paths: tuple = DEFAULT_PROBE_PATHS,
    timeout: float = HEALTH_PROBE_TIMEOUT,
) -> str:
    """Return ``healthy`` or a diagnosable ``unhealthy`` / ``unavailable`` string.

    Auth and library are checked at ``GET /health``, then ``GET /`` on a 404
    or a 5xx. The converter is pdf-epub-scan, which has no ``/health`` route.
    Its probe is ``GET /`` only, the path that returns 200. Asking for
    ``/health`` there is a 404 from the app, or a 429 from Render's edge
    before the app, and either result hides a service that is up.

    A 429 does not fall back to another path. Render's free tier returns 429
    for the caller, not for one path. A second request keeps that penalty
    open. Direct calls from another address can still be 200.

    Failure strings keep the old word and append what failed, including the
    host. For example
    ``unhealthy:GET pdf-epub-scan.onrender.com/ HTTP 429 hibernate-rate-limited``
    or ``unhealthy:GET auth.example/health HTTP 502; GET auth.example/ HTTP 503``.
    """
    base = normalize_service_base_url(service_url)
    if not base:
        return "unavailable:MissingServiceUrl"

    http = client or http_client
    attempts = []
    saw_http = False
    # Host only, so the health JSON shows which URL was called.
    host = base.split("://", 1)[-1]

    for path in paths:
        label = f"{host}{path}"
        try:
            response = await http.get(f"{base}{path}", timeout=timeout)
        except Exception as exc:
            # Still try `/`. A timeout on `/health` during wake-up often
            # clears by the time the root path is requested.
            attempts.append(f"GET {label} {type(exc).__name__}")
            continue

        if response.status_code == 200:
            return "healthy"

        saw_http = True
        attempts.append(describe_probe_http(label, response))
        if response.status_code == 429:
            break

    # An HTTP status means the host answered. No response at all is unavailable.
    kind = "unhealthy" if saw_http else "unavailable"
    return f"{kind}:{'; '.join(attempts)}"


async def _probe_and_store(
    base: str,
    paths: tuple,
    timeout: float = HEALTH_PROBE_TIMEOUT,
    classify_waking: bool = False,
) -> str:
    """Run one probe and remember it. The caller must not cancel this task."""
    try:
        result = await probe_service(base, paths=paths, timeout=timeout)
    except Exception as exc:
        # A cancelled or failed probe must not be cached as a 429, or the
        # backoff would hide a service that is already up.
        result = f"unavailable:{type(exc).__name__}"
    if classify_waking:
        result = classify_converter_probe(result)
    if base:
        _health_probe_cache[base] = (time.monotonic(), result)
    return result


async def cached_probe_service(
    service_url: str,
    paths: tuple = DEFAULT_PROBE_PATHS,
    timeout: float = HEALTH_PROBE_TIMEOUT,
    classify_waking: bool = False,
) -> str:
    """Return a recent probe, or start one and share it with other callers.

    A 200 is reused for ``HEALTH_PROBE_CACHE_SECONDS``. A 429 is reused for
    ``RATE_LIMIT_PROBE_BACKOFF_SECONDS`` so a service is woken once and then
    left alone until Render's penalty for this caller ends.
    Overlapping ``/health`` calls await the same in-flight probe.
    """
    base = normalize_service_base_url(service_url)
    cached = _cached_probe_result(base)
    if cached is not None:
        return cached

    async with _health_probe_lock:
        cached = _cached_probe_result(base)
        if cached is not None:
            return cached
        task = _health_probe_inflight.get(base)
        if task is None or task.done():
            task = asyncio.create_task(
                _probe_and_store(
                    base,
                    paths,
                    timeout=timeout,
                    classify_waking=classify_waking,
                )
            )
            if base:
                _health_probe_inflight[base] = task
    return await task


# Routes

@app.get("/", response_model=Dict[str, str])
async def health_check():
    """Health check endpoint"""
    return {
        "service": "api-gateway",
        "status": "healthy",
        "version": "1.0.0",
        "timestamp": datetime.utcnow().isoformat()
    }

@app.get("/health", response_model=HealthCheck)
async def detailed_health_check():
    """Detailed health check with service dependencies.

    Overall ``status`` is ``healthy``, ``waking`` while the converter (scan)
    is coming up from a free-tier sleep, or ``degraded`` when a dependency
    has actually failed. Each dependency is ``healthy``, ``waking`` plus the
    reason, or ``unhealthy`` / ``unavailable`` plus the status code or
    exception type from the probe. Existing fields are unchanged; ``waking``
    is an additional status value.

    The three probes run together. This response waits at most
    ``HEALTH_PROBE_BUDGET_SECONDS`` so /health stays fast. The converter
    probe may continue up to ``CONVERTER_PROBE_TIMEOUT`` and fills the cache
    for the next call. Render probes this process at ``/``, not ``/health``.
    """
    service_status = {}

    async def one(service_name: str, service_url: str):
        classify_waking = service_name == "converter"
        task = asyncio.create_task(
            cached_probe_service(
                service_url,
                probe_paths_for(service_name),
                timeout=probe_timeout_for(service_name),
                classify_waking=classify_waking,
            )
        )
        try:
            # shield: hitting the budget must not cancel the probe. Cancelling
            # it would miss the cache write and the next call would try again
            # immediately, which is what keeps a 429 alive.
            result = await asyncio.wait_for(asyncio.shield(task), timeout=HEALTH_PROBE_BUDGET_SECONDS)
        except asyncio.TimeoutError:
            cached = _cached_probe_result(normalize_service_base_url(service_url))
            if cached is not None:
                result = cached
            elif classify_waking:
                result = "waking:ProbeInProgress"
            else:
                result = "unavailable:ProbeTimeout"
        if result != "healthy":
            log = logger.info if result.startswith("waking") else logger.warning
            log(
                "Health probe for %s (%s) returned %s",
                service_name,
                service_url,
                result,
            )
        return service_name, result

    for service_name, result in await asyncio.gather(
        *(one(name, url) for name, url in SERVICES.items())
    ):
        service_status[service_name] = result

    return HealthCheck(
        service_name="api-gateway",
        status=overall_health_status(service_status),
        version="1.0.0",
        timestamp=datetime.utcnow(),
        database_connected=True,  # Gateway doesn't have direct DB connection
        dependencies=service_status
    )

# Authentication routes (no auth required)
@app.api_route("/auth/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def auth_proxy(path: str, request: Request):
    """Proxy requests to auth service"""
    return await forward_request("auth", f"/auth/{path}", request)

# Converter routes require a logged-in user, except the public conversion API.
@app.api_route("/api/public/{path:path}", methods=["GET", "POST"])
async def public_convert_proxy(path: str, request: Request):
    """Proxy anonymous conversion, status, and download calls."""
    return await forward_request(
        "converter",
        f"/api/public/{path}",
        request,
        timeout=settings.CONVERT_TIMEOUT,
    )


@app.api_route("/api/convert", methods=["POST"])
async def convert_proxy(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Proxy PDF conversion requests to converter service"""
    # No convert rate limit: retries while Render wakes were counted as real jobs.
    return await forward_request(
        "converter",
        "/api/convert",
        request,
        user,
        timeout=settings.CONVERT_TIMEOUT
    )


@app.api_route("/api/extract-tables", methods=["POST"])
async def extract_tables_proxy(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Proxy PDF table extraction requests to converter service"""
    return await forward_request(
        "converter",
        "/api/extract-tables",
        request,
        user,
        timeout=settings.CONVERT_TIMEOUT
    )

@app.api_route("/api/download/{file_id}", methods=["GET"])
async def download_proxy(file_id: str, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Proxy download requests to converter service"""
    return await forward_request("converter", f"/api/download/{file_id}", request, user)

@app.api_route("/api/status/{conversion_id}", methods=["GET"])
async def status_proxy(conversion_id: str, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Proxy status requests to converter service"""
    return await forward_request("converter", f"/api/status/{conversion_id}", request, user)

# Library routes (auth required)
@app.api_route("/library/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def library_proxy(path: str, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Proxy requests to library service (auth required)"""
    return await forward_request("library", f"/library/{path}", request, user)

# pdf-epub-scan has no /health route. GET / is the check that returns 200.
@app.get("/converter/health")
async def converter_health(request: Request):
    """Proxy the converter's liveness check."""
    return await forward_request("converter", "/", request)

# Error handlers
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Handle HTTP exceptions with a consistent JSON envelope."""
    error = ErrorResponse(
        success=False,
        error_code="GATEWAY_ERROR",
        message=exc.detail,
        details={"status_code": exc.status_code, "path": str(request.url)}
    )
    return JSONResponse(status_code=exc.status_code, content=error.model_dump(mode="json"))

# Startup and shutdown events
@app.on_event("startup")
async def startup_event():
    """Initialize gateway on startup"""
    logger.info("API Gateway starting up...")
    logger.info(f"Auth Service: {SERVICES['auth']}")
    logger.info(f"Converter Service: {SERVICES['converter']}")
    logger.info(f"Library Service: {SERVICES['library']}")

@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    logger.info("API Gateway shutting down...")
    await http_client.aclose()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level=settings.LOG_LEVEL.lower()
    ) 