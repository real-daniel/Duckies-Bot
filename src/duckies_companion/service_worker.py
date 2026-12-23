"""Long-running match detector used by the Windows service host."""

from __future__ import annotations

from collections.abc import Callable
import threading

from .app import report_match
from .service_settings import ServiceSettings
from .tailer import MatchLogTailer


LogCallback = Callable[[str], None]


def run_service_worker(
    settings: ServiceSettings,
    stop_event: threading.Event,
    *,
    log_info: LogCallback = lambda _message: None,
    log_error: LogCallback = lambda _message: None,
) -> None:
    """Tail new matches until the service stop event is set."""

    settings.validate()
    tailer = MatchLogTailer(settings.log_path, poll_seconds=settings.poll_seconds)
    tailer.read_available()
    log_info(f"Watching {settings.log_path}")

    while not stop_event.wait(settings.poll_seconds):
        for match_id in tailer.read_available():
            if stop_event.is_set():
                return
            try:
                delivered = _report_match_with_interruptible_retries(
                    match_id,
                    settings,
                    stop_event,
                )
            except (RuntimeError, ValueError) as exc:
                log_error(f"Could not report match {match_id}: {exc}")
            else:
                if delivered:
                    log_info(f"Reported match {match_id}")


def _report_match_with_interruptible_retries(
    match_id: int,
    settings: ServiceSettings,
    stop_event: threading.Event,
    *,
    attempts: int = 5,
) -> bool:
    """Retry delivery while allowing service-stop requests during backoff."""

    delay = 1.0
    for attempt in range(1, attempts + 1):
        try:
            report_match(match_id, settings.endpoint, settings.token)
            return True
        except ValueError:
            raise
        except RuntimeError:
            if attempt == attempts:
                raise
            if stop_event.wait(delay):
                return False
            delay = min(delay * 2, 10.0)
    return False
