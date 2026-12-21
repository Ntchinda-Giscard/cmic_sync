"""Emails (EF-15 à EF-18) : rapport d'anomalies aux personnes désignées et email de test.

Un échec d'envoi est réessayé puis journalisé ; il n'interrompt jamais le traitement (EF-18).
"""

from __future__ import annotations

import smtplib
import ssl
import time
from collections.abc import Callable
from datetime import datetime, timedelta, tzinfo
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from cmic_sync.config_store import STATE_LAST_ALERT, ConfigStore
from cmic_sync.db.app_models import OrderAnomaly
from cmic_sync.managed_config import ManagedConfig, SmtpConfig
from cmic_sync.sync.store import SyncStore

FREQUENCY_DELAYS = {
    "cycle": timedelta(0),
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
}


class EmailError(Exception):
    pass


def send_email(cfg: SmtpConfig, recipients: list[str], subject: str, body: str) -> None:
    if not cfg.configured or cfg.host is None or cfg.sender is None:
        raise EmailError("SMTP non configuré : serveur et adresse expéditeur requis")
    if not recipients:
        raise EmailError("aucun destinataire")

    message = EmailMessage()
    message["From"] = cfg.sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    message.set_content(body)

    context = ssl.create_default_context()
    try:
        if cfg.security == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                cfg.host, cfg.port, timeout=cfg.timeout_seconds, context=context
            )
        else:
            client = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout_seconds)
        with client:
            if cfg.security == "starttls":
                client.starttls(context=context)
            if cfg.user:
                client.login(cfg.user, cfg.password.get_secret_value() if cfg.password else "")
            client.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        raise EmailError(f"{type(exc).__name__} : {exc}") from exc


def send_with_retry(
    cfg: SmtpConfig,
    recipients: list[str],
    subject: str,
    body: str,
    *,
    attempts: int = 3,
    delay_seconds: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    last_error: EmailError | None = None
    for attempt in range(1, attempts + 1):
        try:
            send_email(cfg, recipients, subject, body)
            return
        except EmailError as exc:
            last_error = exc
            if attempt < attempts:
                sleep(delay_seconds * attempt)
    assert last_error is not None
    raise last_error


def build_anomaly_digest(anomalies: list[OrderAnomaly], tz: tzinfo) -> tuple[str, str]:
    count = len(anomalies)
    subject = f"[Intergiciel pénalités X3] {count} numéro(s) de commande introuvable(s) dans X3"
    lines = [
        "Bonjour,",
        "",
        f"{count} numéro(s) de commande saisi(s) dans l'outil de planification "
        "n'existe(nt) pas dans Sage X3.",
        "Tant qu'ils ne sont pas corrigés, ces commandes ne peuvent pas être bloquées en cas de pénalité.",
        "",
    ]
    for anomaly in anomalies:
        seen = anomaly.first_seen_at.astimezone(tz).strftime("%d/%m/%Y %H:%M")
        lines.append(
            f"- N° saisi : {anomaly.raw_order_number or '(vide)'} | client : {anomaly.customer_name or '-'}"
            f" | livraison : {anomaly.source_ref or '-'} | détecté le {seen}"
        )
    lines += ["", "Message envoyé automatiquement par l'intergiciel de pénalités d'enlèvement."]
    return subject, "\n".join(lines)


def send_anomaly_digest(
    config: ManagedConfig,
    store: SyncStore,
    config_store: ConfigStore,
    *,
    now: datetime,
    tz: tzinfo,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Envoie les anomalies non encore signalées si la fréquence le permet.

    Retourne le nombre d'anomalies signalées. Ne lève jamais d'exception d'envoi (EF-18).
    """
    alerts, smtp = config.alerts, config.smtp
    if not alerts.recipients or not smtp.configured:
        return 0
    last = config_store.get_state(STATE_LAST_ALERT)
    if last and now - datetime.fromisoformat(last["at"]) < FREQUENCY_DELAYS[alerts.frequency]:
        return 0
    anomalies = store.unnotified_anomalies()
    if not anomalies:
        return 0

    subject, body = build_anomaly_digest(anomalies, tz)
    try:
        send_with_retry(smtp, alerts.recipients, subject, body, sleep=sleep)
    except EmailError as exc:
        store.log_event(
            "EMAIL_FAILED",
            f"Échec d'envoi du rapport d'anomalies après plusieurs essais : {exc}",
            level="ERROR",
            details={"recipients": alerts.recipients, "anomalies": len(anomalies)},
        )
        return 0

    store.record_digest_sent([a.id for a in anomalies], alerts.recipients)
    config_store.set_state(STATE_LAST_ALERT, {"at": now.isoformat(), "count": len(anomalies)})
    return len(anomalies)
