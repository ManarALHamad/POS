"""Jinja2 rendering and cookie helpers shared by the HTML routers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.core.config import get_settings
from app.security.deps import ANON_CSRF_COOKIE, Principal
from app.security.tokens import new_token

BASE_DIR = Path(__file__).resolve().parents[1]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# Fixed notices selected by key, so a URL cannot inject arbitrary text into a page.
NOTICES = {
    "registered": "Account created. Check your email for a verification link.",
    "verification_sent": "A new verification link has been sent.",
    "verified": "Email verified. You can now apply to register a business.",
    "applied": "Application submitted. You will be notified when it has been reviewed.",
    "logged_out": "You have been signed out.",
    "approved": "Business approved and owner notified.",
    "rejected": "Application rejected and owner notified.",
    "suspended": "Business suspended and owner notified.",
    "reactivated": "Business reactivated and owner notified.",
    "updated": "Changes saved.",
}


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    principal: Principal | None = None,
    csrf_token: str | None = None,
    status_code: int = 200,
) -> Response:
    settings = get_settings()
    values: dict[str, Any] = {
        "app_name": settings.app_name,
        "principal": principal,
        "csrf_token": csrf_token or (principal.session.csrf_token if principal else None),
        "notice": NOTICES.get(request.query_params.get("notice", "")),
    }
    values.update(context or {})
    return templates.TemplateResponse(request=request, name=name, context=values, status_code=status_code)


def anonymous_csrf_token(request: Request) -> str:
    return request.cookies.get(ANON_CSRF_COOKIE) or new_token()


def with_anonymous_csrf(response: Response, token: str) -> Response:
    response.set_cookie(
        ANON_CSRF_COOKIE, token, httponly=True, samesite="strict",
        secure=get_settings().cookies_secure, path="/",
    )
    return response


def set_session_cookie(response: Response, *, name: str, token: str, max_age: int, path: str = "/") -> None:
    response.set_cookie(
        name, token, max_age=max_age, httponly=True, samesite="lax",
        secure=get_settings().cookies_secure, path=path,
    )


def clear_session_cookie(response: Response, *, name: str, path: str = "/") -> None:
    response.delete_cookie(name, path=path, httponly=True, samesite="lax", secure=get_settings().cookies_secure)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)
