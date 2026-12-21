"""Boucle du service : un cycle à intervalle régulier (EF-01, EF-02, EF-03)."""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy.exc import SQLAlchemyError

from cmic_sync.planning.source import SourceUnavailable
from cmic_sync.runtime import Runtime
from cmic_sync.sync.engine import CycleReport
from cmic_sync.x3.soap import X3Error

log = logging.getLogger(__name__)


def run_once(rt: Runtime) -> CycleReport | None:
    """Exécute un cycle. Une erreur l'interrompt et est journalisée ; le cycle suivant réessaie."""
    try:
        report = rt.sync.run_cycle()
    except (SourceUnavailable, X3Error, SQLAlchemyError) as exc:
        log.error("Cycle interrompu : %s", exc)
        _record_error(rt, f"Cycle interrompu : {exc}", exc)
        return None
    except Exception as exc:  # bug inattendu : le service doit continuer de tourner
        log.exception("Erreur inattendue pendant le cycle")
        _record_error(rt, f"Erreur inattendue : {exc!r}", exc)
        return None
    log.info(report.summary())
    return report


def _record_error(rt: Runtime, message: str, exc: BaseException) -> None:
    try:
        rt.store.log_event("ERROR", message, level="ERROR", details={"type": type(exc).__name__})
    except Exception:  # base applicative elle-même indisponible : le log console suffit
        log.warning("Impossible d'écrire l'erreur dans le journal applicatif")


def run_forever(rt: Runtime, stop: threading.Event) -> None:
    interval = rt.settings.sync_interval_seconds
    log.info(
        "Service démarré : intervalle %ss, simulation=%s, X3=%s",
        interval,
        rt.settings.sync_dry_run,
        rt.settings.x3_backend,
    )
    while not stop.is_set():
        started = time.monotonic()
        run_once(rt)
        stop.wait(max(0.0, interval - (time.monotonic() - started)))
    log.info("Service arrêté")
