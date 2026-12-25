"""FastAPI application factory and ASGI entry point."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import get_engine
from app.security.deps import AuthenticationRequired
from app.web import auth as auth_routes
from app.web import pos_api as pos_routes
from app.web import superadmin as superadmin_routes
from app.web.templating import render, templates

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
    ),
}


def _wants_json(request: Request) -> bool:
    return request.url.path.startswith(("/api/", "/superadmin/api/"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("Starting %s in %s mode", settings.app_name, settings.app_env)
    yield
    logger.info("Application shutdown complete")


def create_app() -> FastAPI:
    """Build and configure the web application."""
    settings = get_settings()
    application = FastAPI(title=settings.app_name, lifespan=lifespan)
    application.mount(
        "/static",
        StaticFiles(directory=str(BASE_DIR / "static")),
        name="static",
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        if request.url.path.startswith(("/api/", "/superadmin", "/dashboard", "/shops/")):
            response.headers.setdefault("Cache-Control", "no-store")
        if settings.cookies_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @application.exception_handler(AuthenticationRequired)
    async def authentication_required(request: Request, exc: AuthenticationRequired) -> Response:
        if _wants_json(request):
            return JSONResponse(status_code=401, content={"detail": "Authentication required."})
        target = "/superadmin/login" if exc.scope == "platform" else "/login"
        return RedirectResponse(target, status_code=303)

    @application.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # HTML error pages for browser navigation; JSON for APIs and form/API writes.
        if _wants_json(request) or request.method != "GET":
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
        return render(
            request, "error.html", {"status_code": exc.status_code, "detail": exc.detail},
            status_code=exc.status_code,
        )

    application.include_router(auth_routes.router)
    application.include_router(superadmin_routes.router)
    application.include_router(pos_routes.router)

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled error for %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "An internal server error occurred."},
        )

    @application.get("/", name="welcome")
    async def welcome(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={"app_name": settings.app_name},
        )

    @application.get("/health", name="health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/db/ready", name="database_readiness")
    async def database_readiness():
        try:
            with get_engine(settings).connect() as connection:
                connection.execute(text("SELECT 1"))
        except (RuntimeError, SQLAlchemyError):
            logger.warning("Database readiness check failed")
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable"},
            )
        return {"status": "ready"}

    return application


app = create_app()
