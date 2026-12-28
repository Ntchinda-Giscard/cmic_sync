"""Pages de l'interface d'administration (section 6, EF-13, EF-19)."""

from __future__ import annotations

import csv
import hmac
import io
import json
import logging
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import FormData

from cmic_sync.admins import admin_count, authenticate, change_password
from cmic_sync.config_store import STATE_LAST_ALERT, STATE_LAST_CYCLE
from cmic_sync.domain import TargetType
from cmic_sync.managed_config import SECTIONS, AlertConfig, ManagedConfig, SmtpConfig, is_email
from cmic_sync.notify import EmailError, send_email
from cmic_sync.service import Service
from cmic_sync.web.forms import FORMS, SectionForm, display_values, parse_section, secrets_set
from cmic_sync.web.queries import (
    EVENT_TYPES,
    LEVELS,
    TYPE_GROUPS,
    LogFilter,
    dashboard_counts,
    iter_logs,
    list_anomalies,
    list_blocks,
    query_logs,
    recent_events,
)
from cmic_sync.worker import run_once

log = logging.getLogger(__name__)
router = APIRouter()

PER_PAGE = 50
HOLD_CHOICES = (
    (0, "Aucune : peut être rebloqué dès le prochain cycle"),
    (24, "24 heures"),
    (72, "3 jours"),
    (168, "7 jours"),
    (720, "30 jours"),
)


class LoginRequired(Exception):
    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


class CsrfError(Exception):
    pass


class LoginThrottle:
    """Au plus 5 échecs de connexion par adresse IP et identifiant sur 15 minutes."""

    def __init__(self, max_failures: int = 5, window_seconds: float = 900) -> None:
        self._max = max_failures
        self._window = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        attempts = self._failures.setdefault(key, deque())
        while attempts and now - attempts[0] > self._window:
            attempts.popleft()
        return attempts

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self._max

    def failure(self, key: str) -> None:
        with self._lock:
            self._recent(key, time.monotonic()).append(time.monotonic())

    def success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


# --- Outils communs ---


def get_service(request: Request) -> Service:
    return request.app.state.service


def current_user(request: Request) -> str | None:
    return request.session.get("user")


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = secrets.token_urlsafe(32)
    return token


def require_admin(request: Request) -> str:
    user = current_user(request)
    if not user:
        query = f"?{request.url.query}" if request.url.query else ""
        raise LoginRequired(request.url.path + query)
    return user


async def checked_form(request: Request) -> FormData:
    form = await request.form()
    expected = request.session.get("csrf")
    sent = form.get("csrf")
    if not expected or not isinstance(sent, str) or not hmac.compare_digest(sent, expected):
        raise CsrfError
    return form


def flash(request: Request, message: str, kind: str = "success") -> None:
    request.session["flashes"] = [*request.session.get("flashes", []), {"kind": kind, "text": message}]


def render(request: Request, template: str, *, status_code: int = 200, **context: Any) -> Response:
    base = {
        "user": current_user(request),
        "csrf": csrf_token(request),
        "flashes": request.session.pop("flashes", []),
    }
    return request.app.state.templates.TemplateResponse(
        request, template, {**base, **context}, status_code=status_code
    )


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


def short_error(exc: BaseException) -> str:
    detail = getattr(exc, "orig", None) if isinstance(exc, SQLAlchemyError) else None
    message = str(detail or exc) or type(exc).__name__
    return message.splitlines()[0][:300]


def load_config(service: Service) -> tuple[ManagedConfig, str | None]:
    try:
        return service.load_config(), None
    except Exception as exc:
        log.exception("Paramètres illisibles")
        return ManagedConfig.from_env(service.settings), short_error(exc)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# --- Santé, connexion ---


@router.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    service = get_service(request)
    try:
        with service.app_engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return JSONResponse({"status": "error", "detail": "base propre inaccessible"}, status_code=503)
    worker = request.app.state.worker
    if worker is not None and not worker.alive:
        return JSONResponse({"status": "error", "detail": "boucle de traitement arrêtée"}, status_code=503)
    return JSONResponse({"status": "ok"})


@router.get("/login")
def login_form(request: Request, next: str = "/") -> Response:
    if current_user(request):
        return redirect(safe_next(next))
    no_admin = admin_count(get_service(request).sessions) == 0
    return render(request, "login.html", title="Connexion", next=safe_next(next), no_admin=no_admin)


@router.post("/login")
def login(request: Request, form: FormData = Depends(checked_form)) -> Response:
    service = get_service(request)
    username = str(form.get("username") or "").strip()[:64]
    password = str(form.get("password") or "")[:256]
    next_path = safe_next(str(form.get("next") or "/"))
    key = f"{client_ip(request)}|{username.lower()}"
    throttle: LoginThrottle = request.app.state.login_throttle

    def failed(message: str, status_code: int) -> Response:
        return render(
            request,
            "login.html",
            status_code=status_code,
            title="Connexion",
            error=message,
            username=username,
            next=next_path,
            no_admin=False,
        )

    if throttle.blocked(key):
        return failed("Trop de tentatives échouées : réessayer dans 15 minutes.", 429)
    if not authenticate(service.sessions, username, password):
        throttle.failure(key)
        service.store.log_event(
            "AUTH",
            f"Échec de connexion ({username or 'identifiant vide'})",
            level="WARNING",
            details={"ip": client_ip(request)},
        )
        return failed("Identifiant ou mot de passe incorrect.", 401)

    throttle.success(key)
    request.session.clear()  # nouvelle session : pas de fixation de session
    request.session["user"] = username
    request.session["csrf"] = secrets.token_urlsafe(32)
    service.store.log_event("AUTH", f"Connexion de {username}", details={"ip": client_ip(request)})
    return redirect(next_path)


@router.post("/logout")
def logout(request: Request, form: FormData = Depends(checked_form)) -> Response:
    request.session.clear()
    return redirect("/login")


# --- Tableau de bord ---


def _warnings(
    config: ManagedConfig, service: Service, last_cycle: dict[str, Any] | None
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []

    def add(text_: str, href: str, kind: str = "warning") -> None:
        out.append({"text": text_, "href": href, "kind": kind})

    if not config.processing.enabled:
        add("Traitement arrêté : aucun cycle automatique n'est exécuté.", "/settings/processing", "error")
    if not config.source.configured and not service.settings.source_database_url:
        add("Base de l'outil de planification non configurée.", "/settings/source", "error")
    if config.processing.dry_run:
        add(
            "Mode simulation : aucune écriture dans X3, les blocages sont seulement journalisés.",
            "/settings/processing",
            "info",
        )
    if config.x3.backend == "fake":
        add("X3 simulé : les numéros sont vérifiés par leur format, pas dans X3.", "/settings/x3", "info")
    if last_cycle and last_cycle.get("penalty_data_available") is False:
        add(
            "Aucun retard calculable au dernier cycle (aucune livraison lue) : "
            "seule la détection des numéros inconnus d'X3 fonctionne.",
            "/logs",
            "info",
        )
    missing = [
        label
        for target_type, label in (
            (TargetType.ORDER, "des commandes (X3_ORDER_BLOCK_PUBLICATION)"),
            (TargetType.CUSTOMER, "des clients (X3_CUSTOMER_BLOCK_PUBLICATION)"),
        )
        if not config.x3.block_publication(target_type)
        and (target_type is TargetType.ORDER or config.processing.account_target == "customer")
    ]
    if missing:
        consequence = (
            "renseigner avant de quitter la simulation"
            if config.processing.dry_run
            else "les blocages correspondants échoueront"
        )
        add(
            f"Web service X3 de blocage {' et '.join(missing)} non renseigné : {consequence}.",
            "/settings/processing",
            "info" if config.processing.dry_run else "error",
        )
    if not config.smtp.configured:
        add("Serveur SMTP non configuré : le rapport d'anomalies ne peut pas être envoyé.", "/settings/smtp")
    if not config.alerts.recipients:
        add("Aucune personne désignée pour recevoir le rapport d'anomalies.", "/settings/alerts")
    return out


@router.get("/")
def dashboard(request: Request, user: str = Depends(require_admin)) -> Response:
    service = get_service(request)
    config, config_error = load_config(service)
    last_cycle = service.config_store.get_state(STATE_LAST_CYCLE)
    worker = request.app.state.worker
    return render(
        request,
        "dashboard.html",
        title="Tableau de bord",
        nav="dashboard",
        config=config,
        config_error=config_error,
        counts=dashboard_counts(service.sessions, datetime.now(UTC)),
        last_cycle=last_cycle,
        last_alert=service.config_store.get_state(STATE_LAST_ALERT),
        worker_alive=worker is not None and worker.alive,
        worker_busy=worker is not None and worker.busy,
        warnings=_warnings(config, service, last_cycle),
        events=recent_events(service.sessions, 12),
    )


@router.post("/service/{action}")
def service_action(
    request: Request, action: str, user: str = Depends(require_admin), form: FormData = Depends(checked_form)
) -> Response:
    service = get_service(request)
    worker = request.app.state.worker
    if action == "run":
        service.store.log_event("SERVICE", f"Cycle lancé manuellement par {user} depuis le tableau de bord")
        if worker is not None and worker.alive:
            worker.trigger_now()
            flash(
                request,
                "Cycle demandé : il démarre dans un instant. Recharger la page pour voir le résultat.",
            )
        else:
            report = run_once(service, force=True, trigger="manuel")
            if report is None:
                flash(request, "Le cycle s'est arrêté sur une erreur : voir le journal.", "error")
            else:
                flash(request, report.summary())
        return redirect("/")
    if action not in ("start", "stop"):
        raise HTTPException(404)

    enabled = action == "start"
    config = service.load_config()
    service.config_store.save_section(
        "processing",
        config.processing.model_copy(update={"enabled": enabled}),
        updated_by=user,
        message=(
            f"Traitement démarré par {user} : cycles automatiques réactivés"
            if enabled
            else f"Traitement arrêté par {user} : plus aucun cycle automatique"
        ),
        event_type="SERVICE",
    )
    if enabled and worker is not None:
        worker.trigger_now()
    flash(request, "Traitement démarré." if enabled else "Traitement arrêté : plus aucun cycle automatique.")
    return redirect("/")


# --- Paramètres ---


def _section_form(name: str) -> SectionForm:
    form = FORMS.get(name)
    if form is None:
        raise HTTPException(404)
    return form


def _render_settings(
    request: Request,
    form: SectionForm,
    config: ManagedConfig,
    *,
    values: dict[str, Any],
    errors: dict[str, str] | None = None,
    status_code: int = 200,
    test_result: tuple[bool, str] | None = None,
    test_value: str = "",
    config_error: str | None = None,
) -> Response:
    service = get_service(request)
    return render(
        request,
        "settings.html",
        status_code=status_code,
        title=form.title,
        nav="settings",
        form=form,
        forms=FORMS,
        values=values,
        errors=errors or {},
        secrets=secrets_set(form, getattr(config, form.name)),
        saved=service.config_store.saved_info(form.name),
        test_result=test_result,
        test_value=test_value,
        config_error=config_error,
    )


@router.get("/settings")
def settings_index(user: str = Depends(require_admin)) -> Response:
    return redirect("/settings/source")


@router.get("/settings/{name}")
def settings_page(request: Request, name: str, user: str = Depends(require_admin)) -> Response:
    form = _section_form(name)
    config, config_error = load_config(get_service(request))
    values = display_values(form, getattr(config, name))
    return _render_settings(request, form, config, values=values, config_error=config_error)


@router.post("/settings/{name}")
def settings_save(
    request: Request, name: str, user: str = Depends(require_admin), data: FormData = Depends(checked_form)
) -> Response:
    form = _section_form(name)
    service = get_service(request)
    config, config_error = load_config(service)
    if config_error:
        flash(request, f"Paramètres enregistrés illisibles : {config_error}", "error")
        return redirect(f"/settings/{name}")

    result = parse_section(form, SECTIONS[name], data, getattr(config, name))
    test_value = str(data.get(form.test_field.name) or "").strip() if form.test_field else ""
    if result.section is None:
        return _render_settings(
            request,
            form,
            config,
            values=result.values,
            errors=result.errors,
            status_code=400,
            test_value=test_value,
        )

    if data.get("action") == "test" and form.test_label:
        outcome = _run_test(service, name, result.section, config, test_value, user)
        return _render_settings(
            request, form, config, values=result.values, test_result=outcome, test_value=test_value
        )

    service.config_store.save_section(name, result.section, updated_by=user)
    flash(request, f"Paramètres « {form.title} » enregistrés.")
    return redirect(f"/settings/{name}")


def _run_test(
    service: Service, name: str, section: Any, config: ManagedConfig, test_value: str, user: str
) -> tuple[bool, str]:
    try:
        if name == "source":
            return True, service.test_source(section)
        if name == "x3":
            return True, service.test_x3(section)
        if name == "smtp":
            assert isinstance(section, SmtpConfig)
            if not is_email(test_value):
                return False, "Indiquer une adresse email valide pour le test."
            send_email(section, [test_value], *_test_email(user))
            service.store.log_event("EMAIL", f"Email de test envoyé à {test_value} par {user}")
            return True, f"Email de test envoyé à {test_value}."
        if name == "alerts":
            assert isinstance(section, AlertConfig)
            if not section.recipients:
                return False, "Aucun destinataire à tester."
            send_email(config.smtp, section.recipients, *_test_email(user))
            service.store.log_event(
                "EMAIL", f"Email de test envoyé à {', '.join(section.recipients)} par {user}"
            )
            return True, f"Email de test envoyé à {', '.join(section.recipients)}."
    except EmailError as exc:
        return False, f"Échec de l'envoi : {exc}"
    except Exception as exc:
        log.info("Test %s en échec", name, exc_info=True)
        return False, f"Échec : {short_error(exc)}"
    return False, "Aucun test pour cette section."


def _test_email(user: str) -> tuple[str, str]:
    return (
        "[Intergiciel pénalités X3] Email de test",
        f"Ceci est un email de test envoyé depuis l'interface d'administration par {user}.\n"
        "Si vous le recevez, l'envoi des rapports d'anomalies fonctionne.",
    )


# --- Blocages (EF-13) ---


@router.get("/blocks")
def blocks(request: Request, state: str = "active", user: str = Depends(require_admin)) -> Response:
    active = state != "released"
    rows = list_blocks(get_service(request).sessions, active=active)
    return render(request, "blocks.html", title="Blocages", nav="blocks", rows=rows, active=active)


@router.get("/blocks/{block_id}")
def block_detail(request: Request, block_id: int, user: str = Depends(require_admin)) -> Response:
    block = get_service(request).store.get_block(block_id)
    if block is None:
        raise HTTPException(404)
    return render(
        request,
        "block.html",
        title=f"Blocage n° {block.id}",
        nav="blocks",
        block=block,
        hold_choices=HOLD_CHOICES,
        errors={},
        values={"hold_hours": 72},
    )


@router.post("/blocks/{block_id}/release")
def block_release(
    request: Request,
    block_id: int,
    user: str = Depends(require_admin),
    data: FormData = Depends(checked_form),
) -> Response:
    service = get_service(request)
    block = service.store.get_block(block_id)
    if block is None:
        raise HTTPException(404)
    reason = str(data.get("reason") or "").strip()
    try:
        hold_hours = int(str(data.get("hold_hours") or "0"))
    except ValueError:
        hold_hours = -1
    errors: dict[str, str] = {}
    if len(reason) < 5:
        errors["reason"] = "Motif obligatoire (5 caractères minimum)."
    if hold_hours not in dict(HOLD_CHOICES):
        errors["hold_hours"] = "Durée non autorisée."
    if errors:
        return render(
            request,
            "block.html",
            status_code=400,
            title=f"Blocage n° {block.id}",
            nav="blocks",
            block=block,
            hold_choices=HOLD_CHOICES,
            errors=errors,
            values={"reason": reason, "hold_hours": hold_hours},
        )
    try:
        service.release_block(block_id, reason=reason[:400], by=user, hold_hours=hold_hours)
    except LookupError as exc:
        flash(request, str(exc).capitalize() + ".", "error")
        return redirect(f"/blocks/{block_id}")
    except Exception as exc:  # X3 a refusé ou est injoignable : rien n'est noté levé
        log.warning("Déblocage manuel %s impossible", block_id, exc_info=True)
        flash(request, f"Déblocage impossible, le blocage reste actif : {short_error(exc)}", "error")
        return redirect(f"/blocks/{block_id}")
    flash(request, f"Blocage {block.target_type} {block.target_key} levé.")
    return redirect("/blocks")


# --- Anomalies (EF-14) ---


@router.get("/anomalies")
def anomalies(request: Request, state: str = "open", user: str = Depends(require_admin)) -> Response:
    open_ = state != "resolved"
    rows = list_anomalies(get_service(request).sessions, open_=open_)
    return render(request, "anomalies.html", title="Anomalies", nav="anomalies", rows=rows, open_=open_)


# --- Journal ---


def _page(request: Request) -> int:
    try:
        return max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        return 1


@router.get("/logs")
def logs(request: Request, user: str = Depends(require_admin)) -> Response:
    service = get_service(request)
    log_filter = LogFilter.from_params(request.query_params)
    page = _page(request)
    rows, total = query_logs(service.sessions, log_filter, service.tz, page=page, per_page=PER_PAGE)
    return render(
        request,
        "logs.html",
        title="Journal",
        nav="logs",
        events=rows,
        total=total,
        page=page,
        pages=max(1, math.ceil(total / PER_PAGE)),
        f=log_filter,
        event_types=EVENT_TYPES,
        type_groups=TYPE_GROUPS,
        levels=LEVELS,
    )


_CSV_HEADER = (
    "Date",
    "Niveau",
    "Événement",
    "Commande",
    "Client",
    "Web service X3",
    "Montant",
    "Message",
    "Détails",
)
_EVENT_LABELS = dict(EVENT_TYPES)


def _web_service_cell(event: Any) -> str:
    if not event.web_service:
        return ""
    simulated = isinstance(event.details, dict) and event.details.get("simulated")
    return f"{event.web_service} (simulation, non appelé)" if simulated else event.web_service


def _csv_cell(value: object) -> str:
    text_ = "" if value is None else str(value)
    # Protection contre l'injection de formules dans Excel (numéros saisis à la main dans la source).
    return "'" + text_ if text_[:1] in ("=", "+", "-", "@", "\t", "\r") else text_


@router.get("/logs.csv")
def logs_csv(request: Request, user: str = Depends(require_admin)) -> StreamingResponse:
    service = get_service(request)
    log_filter = LogFilter.from_params(request.query_params)
    tz = service.tz

    def rows() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";")
        buffer.write("\ufeff")  # BOM : Excel reconnaît l'UTF-8
        writer.writerow(_CSV_HEADER)
        for event in iter_logs(service.sessions, log_filter, tz):
            amount = (
                "" if event.penalty_amount is None else format(event.penalty_amount, "f").replace(".", ",")
            )
            writer.writerow(
                [
                    _csv_cell(v)
                    for v in (
                        event.occurred_at.astimezone(tz).strftime("%d/%m/%Y %H:%M:%S"),
                        event.level,
                        _EVENT_LABELS.get(event.event_type, event.event_type),
                        event.order_number,
                        event.customer,
                        _web_service_cell(event),
                        amount,
                        event.message,
                        "" if event.details is None else _json(event.details),
                    )
                ]
            )
            if buffer.tell() > 64_000:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        yield buffer.getvalue()

    filename = f"journal-intergiciel-{datetime.now(tz):%Y%m%d-%H%M}.csv"
    return StreamingResponse(
        rows(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


# --- Compte ---


@router.get("/account")
def account(request: Request, user: str = Depends(require_admin)) -> Response:
    return render(request, "account.html", title="Mon compte", nav="account", errors={})


@router.post("/account")
def account_save(
    request: Request, user: str = Depends(require_admin), data: FormData = Depends(checked_form)
) -> Response:
    service = get_service(request)
    current = str(data.get("current") or "")
    new = str(data.get("new") or "")
    if new != str(data.get("confirm") or ""):
        return render(
            request,
            "account.html",
            status_code=400,
            title="Mon compte",
            nav="account",
            errors={"confirm": "Les deux saisies ne correspondent pas."},
        )
    try:
        change_password(service.sessions, user, current, new)
    except ValueError as exc:
        return render(
            request,
            "account.html",
            status_code=400,
            title="Mon compte",
            nav="account",
            errors={"new" if "nouveau" in str(exc) else "current": str(exc).capitalize() + "."},
        )
    service.store.log_event("AUTH", f"Mot de passe modifié par {user}")
    flash(request, "Mot de passe modifié.")
    return redirect("/account")
