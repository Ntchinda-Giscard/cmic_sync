"""Boucle du service : un cycle à intervalle régulier (EF-01, EF-02, EF-03).

Après chaque cycle : rapport d'anomalies par email selon la fréquence choisie (EF-15 à EF-18) et,
une fois par jour, purge du journal au-delà de la durée de rétention.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from cmic_sync.config_store import STATE_LAST_CYCLE, STATE_LAST_PURGE
from cmic_sync.managed_config import ManagedConfig
from cmic_sync.notify import send_anomaly_digest
from cmic_sync.planning.source import SourceUnavailable
from cmic_sync.service import Service
from cmic_sync.sync.engine import CycleReport
from cmic_sync.x3.soap import X3Error

log = logging.getLogger(__name__)

PURGE_EVERY = timedelta(days=1)


def run_once(service: Service, *, force: bool = False, trigger: str = "auto") -> CycleReport | None:
    """Exécute un cycle (sauf si le traitement est arrêté et que `force` est faux).

    Une erreur interrompt le cycle et est journalisée ; le cycle suivant réessaie (EF-03).
    """
    try:
        config = service.load_config()
    except Exception as exc:  # base propre illisible ou SECRET_KEY changée
        log.exception("Paramètres illisibles")
        _record_error(service, f"Paramètres illisibles, cycle non lancé : {exc}", exc)
        return None
    if not force and not config.processing.enabled:
        return None

    started = datetime.now(UTC)
    report: CycleReport | None = None
    error: str | None = None
    try:
        report = service.sync_engine(config).run_cycle()
    except (SourceUnavailable, X3Error, SQLAlchemyError) as exc:
        error = f"Cycle interrompu : {exc}"
        log.error(error)
        _record_error(service, error, exc)
    except Exception as exc:  # bug inattendu : le service doit continuer de tourner
        error = f"Erreur inattendue : {exc!r}"
        log.exception("Erreur inattendue pendant le cycle")
        _record_error(service, error, exc)
    else:
        log.info(report.summary())

    _save_cycle_state(service, started, report, error, trigger)
    _after_cycle(service, config)
    return report


def _record_error(service: Service, message: str, exc: BaseException) -> None:
    try:
        service.store.log_event("ERROR", message, level="ERROR", details={"type": type(exc).__name__})
    except Exception:  # base propre elle-même indisponible : le log console suffit
        log.warning("Impossible d'écrire l'erreur dans le journal applicatif")


def _save_cycle_state(
    service: Service, started: datetime, report: CycleReport | None, error: str | None, trigger: str
) -> None:
    try:
        service.config_store.set_state(
            STATE_LAST_CYCLE,
            {
                "started_at": started.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "ok": report is not None,
                "summary": report.summary() if report else None,
                "error": error,
                "trigger": trigger,
                "penalty_data_available": report.penalty_data_available if report else None,
            },
        )
    except Exception:
        log.warning("Impossible d'enregistrer l'état du dernier cycle", exc_info=True)


def _after_cycle(service: Service, config: ManagedConfig) -> None:
    now = datetime.now(UTC)
    try:
        sent = send_anomaly_digest(config, service.store, service.config_store, now=now, tz=service.tz)
        if sent:
            log.info("Rapport d'anomalies envoyé (%s anomalie(s))", sent)
    except Exception:  # EF-18 : un problème d'email n'arrête jamais le traitement
        log.exception("Envoi du rapport d'anomalies impossible")
    try:
        last = service.config_store.get_state(STATE_LAST_PURGE)
        if last is None or now - datetime.fromisoformat(last["at"]) >= PURGE_EVERY:
            cutoff = now - timedelta(days=config.processing.log_retention_days)
            deleted = service.store.purge_events(cutoff)
            service.config_store.set_state(STATE_LAST_PURGE, {"at": now.isoformat(), "deleted": deleted})
    except Exception:
        log.exception("Purge du journal impossible")


class WorkerLoop:
    """Exécute les cycles dans un thread ; l'interface peut demander un cycle immédiat."""

    def __init__(self, service: Service) -> None:
        self._service = service
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._force = False
        self._cycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def busy(self) -> bool:
        return self._cycle_lock.locked()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run_forever, name="cmic-sync-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def trigger_now(self) -> None:
        self._force = True
        self._wake.set()

    def run_forever(self) -> None:
        log.info("Boucle de traitement démarrée")
        while not self._stop.is_set():
            force, self._force = self._force, False
            started = time.monotonic()
            with self._cycle_lock:
                run_once(self._service, force=force, trigger="manuel" if force else "auto")
            interval = self._interval()
            self._wake.wait(max(1.0, interval - (time.monotonic() - started)))
            self._wake.clear()
        log.info("Boucle de traitement arrêtée")

    def _interval(self) -> float:
        try:
            return float(self._service.load_config().processing.interval_seconds)
        except Exception:
            return float(self._service.settings.sync_interval_seconds)
