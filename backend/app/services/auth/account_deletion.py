"""Erase account content while preserving a disabled billing reference."""
import secrets
import shutil
import time
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infra.config import settings
from app.infra.security import hash_session_token, verify_password
from app.models.ai_usage import AIUsage
from app.models.billing import BillingSubscription, BillingUsage, BillingWebhookEvent
from app.models.interview import InterviewSession, InterviewTurn
from app.models.refresh_session import RefreshSession
from app.models.resume import JobPost, OptimizationRecord, Resume, ResumeChatMessage, ResumeUploadJob
from app.models.user import PasswordResetToken, ProviderIdentity, User
from app.services.upload_recovery import expire_uploads
from app.state.models import AgentEvent, AgentSession


def locked_account(db: Session, uid: int) -> User:
    """Serialize changes to the user's deletion credentials."""
    user = db.query(User).filter_by(id=uid, is_active=True).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(401, "inactive_account")
    return user


def issue_code(user: User) -> str:
    """Google-only users must confirm mailbox access within ten minutes."""
    if user.has_password:
        raise HTTPException(400, "password_required")
    code = secrets.token_hex(8)
    user.deletion_digest = hash_session_token(code)
    user.deletion_expires = int(time.time()) + 600
    return code


def _verified(user: User, credential: str) -> bool:
    """Never accept an email challenge as a substitute for a configured password."""
    if user.hashed_password:
        return verify_password(credential, user.hashed_password)
    return (user.deletion_expires or 0) > time.time() and secrets.compare_digest(
        user.deletion_digest or "", hash_session_token(credential)
    )


def _clear_billing(db: Session, uid: int) -> None:
    """Require closure of all potentially renewable agreements and minimize retained data."""
    subscriptions = db.query(BillingSubscription).filter_by(user_id=uid).with_for_update().all()
    if any(item.status not in {"CANCELLED", "EXPIRED"} for item in subscriptions):
        raise HTTPException(409, "subscription_unresolved")
    for item in subscriptions:
        item.raw_payload = None
        resource = BillingWebhookEvent.raw_payload["resource"]
        db.query(BillingWebhookEvent).filter(
            BillingWebhookEvent.provider == item.provider,
            (resource["id"].as_string() == item.provider_subscription_id)
            | (resource["billing_agreement_id"].as_string() == item.provider_subscription_id),
        ).update({"raw_payload": None}, synchronize_session=False)


def _remove_files(paths: set[str], uid: int) -> None:
    """Limit deletion to direct uploads and this user's isolated export folder."""
    root = Path(settings.UPLOAD_DIR).resolve()
    exports = root / "exports" / str(uid)
    if exports.is_symlink() or exports.parent.is_symlink():
        raise HTTPException(409, "storage_review_required")
    files = [Path(value) for value in paths]
    if any(path.parent.resolve() != root or path.is_symlink() for path in files):
        raise HTTPException(409, "storage_review_required")
    if exports.exists():
        shutil.rmtree(exports)
    for path in files:
        path.unlink(missing_ok=True)


def delete_account(db: Session, uid: int, credential: str) -> None:
    """Delete dependent rows before their parents and invalidate all login methods."""
    user = locked_account(db, uid)
    if not _verified(user, credential):
        raise HTTPException(403, "invalid_credential")
    expire_uploads(db, uid)
    jobs = db.query(ResumeUploadJob).filter_by(user_id=uid)
    if jobs.filter(ResumeUploadJob.status.in_(["queued", "processing"])).first():
        raise HTTPException(409, "upload_in_progress")
    _clear_billing(db, uid)
    resumes = db.query(Resume).filter_by(owner_id=uid)
    paths = {path for path, in resumes.with_entities(Resume.file_path) if path}
    paths.update(path for path, in jobs.with_entities(ResumeUploadJob.file_path) if path)
    ids = select(Resume.id).where(Resume.owner_id == uid)
    sessions = select(AgentSession.id).where(AgentSession.user_id == uid)
    interviews = select(InterviewSession.id).where(InterviewSession.user_id == uid)
    db.query(AgentEvent).filter(AgentEvent.session_id.in_(sessions)).delete(False)
    db.query(InterviewTurn).filter(InterviewTurn.session_id.in_(interviews)).delete(False)
    db.query(ResumeChatMessage).filter(ResumeChatMessage.resume_id.in_(ids)).delete(False)
    db.query(OptimizationRecord).filter(OptimizationRecord.resume_id.in_(ids)).delete(False)
    for model in (AgentSession, InterviewSession, JobPost, AIUsage, BillingUsage,
                  ProviderIdentity, PasswordResetToken, RefreshSession, ResumeUploadJob):
        db.query(model).filter_by(user_id=uid).delete(False)
    resumes.delete(False)
    user.email = f"{secrets.token_hex(20)}@deleted.invalid"
    user.email_verified_at = None
    user.full_name = user.hashed_password = user.deletion_digest = None
    user.deletion_expires = None
    user.is_active = user.is_superuser = False
    db.flush()
    _remove_files(paths, uid)
    db.commit()
