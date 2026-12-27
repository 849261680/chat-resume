"""Operational alerts must expire after recovery."""
from app.runtime import operations


def test_failed_jobs_and_stalled_scan(monkeypatch):
    """A stalled loop stays unhealthy even after transient incident expiry."""
    monkeypatch.setattr(operations, "_last_scan", 0)
    monkeypatch.setattr(operations, "_incidents", {})
    monkeypatch.setattr(operations, "monotonic", lambda: 100)
    assert operations.ready()
    operations.report("webhook")
    assert not operations.ready()
    monkeypatch.setattr(operations, "monotonic", lambda: 4000)
    assert not operations.ready()
    operations.scanned()
    assert operations.ready()
