import time
import uuid
from collections.abc import AsyncIterator
from collections import defaultdict
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.routers import auth, imports, cases, field, payments, dashboards, consent, settlements, governance


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.validate_production_security()
    yield


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    description="Explainable Debt Collections & Recovery Operations Platform",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Correlation-ID"],
)

_LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)
LOGIN_WINDOW_SECONDS = 60
LOGIN_MAX_PER_WINDOW = 15

@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    correlation_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))

    if request.url.path == "/api/v1/auth/login" and request.method == "POST":
        forwarded = request.headers.get("X-Forwarded-For")
        raw_host = request.client.host if request.client else "unknown"
        client_ip = forwarded.split(",")[0].strip() if forwarded else raw_host

        # Enforce rate limiting on external IPs; skip internal ASGI test transport unless X-Forwarded-For is explicitly sent
        is_internal_test = (settings.APP_ENV == "test") or (not forwarded and raw_host in {"127.0.0.1", "testclient"})
        if not is_internal_test:
            now = time.time()
            recent = [ts for ts in _LOGIN_ATTEMPTS[client_ip] if now - ts < LOGIN_WINDOW_SECONDS]
            if len(recent) >= LOGIN_MAX_PER_WINDOW:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Too many login attempts. Try again in 60 seconds."},
                )
            recent.append(now)
            _LOGIN_ATTEMPTS[client_ip] = recent

    response = await call_next(request)
    response.headers["X-Correlation-ID"] = correlation_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(self), microphone=(self)"
    return response

app.include_router(auth.router, prefix="/api/v1")
app.include_router(imports.router, prefix="/api/v1")
app.include_router(cases.router, prefix="/api/v1")
app.include_router(field.router, prefix="/api/v1")
app.include_router(payments.router, prefix="/api/v1")
app.include_router(dashboards.router, prefix="/api/v1")
app.include_router(consent.router, prefix="/api/v1")
app.include_router(settlements.router, prefix="/api/v1")
app.include_router(governance.router, prefix="/api/v1")

@app.get("/api/v1/health")
async def health_check():
    return {"status": "ok", "service": settings.APP_NAME}