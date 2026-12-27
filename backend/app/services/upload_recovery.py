"""Recover abandoned resume imports without accepting late worker results."""
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.infra.config import settings
from app.models.resume import ResumeUploadJob

logger = logging.getLogger(__name__)


def _cleanup(job: ResumeUploadJob) -> None:
    """Only remove an upload directly inside the configured staging directory."""
    if not job.file_path:
        return
    path = Path(job.file_path)
    if path.parent.resolve() != Path(settings.UPLOAD_DIR).resolve() or path.is_symlink():
        logger.warning("upload.cleanup.invalid_path job_id=%s", job.id)
        return
    try:
        path.unlink(missing_ok=True)
        job.file_path = None
    except OSError:
        logger.warning("upload.cleanup.failed job_id=%s", job.id)


def expire_uploads(db: Session, uid: int | None = None) -> int:
    """Fail stale jobs under lock. The caller owns the surrounding transaction."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
    job = ResumeUploadJob
    query = db.query(job).filter(
        job.status.in_(["queued", "processing"]),
        func.coalesce(job.updated_at, job.created_at) < cutoff,
    )
    if uid is not None:
        query = query.filter_by(user_id=uid)
    rows = query.with_for_update(skip_locked=True).populate_existing().all()
    for row in rows:
        row.status = "failed"
        row.error = "upload_interrupted"
        _cleanup(row)
    db.flush()
    return len(rows)
