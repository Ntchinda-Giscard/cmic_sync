"""Application web : interface d'administration + boucle de traitement dans le même processus."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cmic_sync.security import SecretKeyError
from cmic_sync.service import Service
from cmic_sync.web import views
from cmic_sync.web.queries import EVENT_TYPES
from cmic_sync.worker import WorkerLoop

WEB_DIR = Path(__file__).parent
SESSION_MAX_AGE = 8 * 3600

_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_static = scope["path"].startswith("/static/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if not is_static:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _session_secret(secret_key: str) -> str:
    # Clé dérivée : la clé de chiffrement des mots de passe n'est pas réutilisée telle quelle.
    return hmac.new(secret_key.encode(), b"cmic-sync/session", hashlib.sha256).hexdigest()


def _templates(service: Service) -> Jinja2Templates:
    templates = Jinja2Templates(directory=WEB_DIR / "templates")
    tz = service.tz

    def dt(value: datetime | str | None, fmt: str = "%d/%m/%Y %H:%M:%S") -> str:
        if not value:
            return ""
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.astimezone(tz).strftime(fmt)

    def money(value: Decimal | None) -> str:
        if value is None:
            return ""
        return f"{value:,.2f}".replace(",", "\u202f").replace(".", ",")

    templates.env.filters["dt"] = dt
    templates.env.filters["money"] = money
    templates.env.globals["event_labels"] = dict(EVENT_TYPES)
    templates.env.globals["timezone"] = service.settings.display_timezone
    return templates


def create_app(service: Service, *, start_worker: bool = True) -> FastAPI:
    secret_key = service.settings.secret_key
    if secret_key is None:
        raise SecretKeyError(
            "SECRET_KEY est requise pour l'interface : en générer une avec `cmic-sync gen-secret`"
        )
    worker = WorkerLoop(service) if start_worker else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if worker is not None:
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    app = FastAPI(
        title="Intergiciel pénalités X3",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.worker = worker
    app.state.templates = _templates(service)
    app.state.login_throttle = views.LoginThrottle()

    app.add_middleware(
        SessionMiddleware,
        secret_key=_session_secret(secret_key.get_secret_value()),
        session_cookie="cmic_session",
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=service.settings.session_cookie_secure,
    )
    app.add_middleware(SecurityHeaders)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    app.include_router(views.router)

    @app.exception_handler(views.LoginRequired)
    async def _login_required(_request: Request, exc: views.LoginRequired) -> Response:
        return RedirectResponse(f"/login?next={quote(exc.next_path, safe='/')}", status_code=303)

    @app.exception_handler(views.CsrfError)
    async def _csrf(request: Request, _exc: views.CsrfError) -> Response:
        return views.render(
            request,
            "error.html",
            status_code=403,
            title="Formulaire expiré",
            message=(
                "Le formulaire a expiré ou ne vient pas de cette interface. "
                "Recharger la page puis recommencer."
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        messages = {404: "Page introuvable.", 405: "Action non autorisée."}
        return views.render(
            request,
            "error.html",
            status_code=exc.status_code,
            title=f"Erreur {exc.status_code}",
            message=messages.get(exc.status_code, str(exc.detail)),
        )

    return app
