"""Expose a single process-local health flag without order or user details."""
from time import monotonic

_last_scan = monotonic()
_incidents: dict[str, float] = {}


def report(category: str) -> None:
    """Keep failures visible across a scheduled availability check."""
    _incidents[category] = monotonic() + 3600


def scanned() -> None:
    """Record completion of a reconciliation batch."""
    global _last_scan
    _last_scan = monotonic()


def ready() -> bool:
    """Allow the full batch timeout plus scheduling headroom."""
    now = monotonic()
    return now - _last_scan < 1200 and not any(t > now for t in _incidents.values())
