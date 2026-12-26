"""统一套餐权益、当前用量和写入时的额度校验。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.billing import BillingSubscription, BillingUsage
from app.models.resume import Resume, ResumeChatMessage
from app.models.user import User
from app.services.creem import paid_period
from app.services.paypal_payments import current_payment_refunded


@dataclass(frozen=True)
class Plan:
    """数量为 None 时不限量。"""

    name: Literal["free", "plus"]
    resumes: int | None
    monthly_interviews: int | None
    monthly_ai: int
    monthly_targets: int | None
    jd_ocr: bool
    pdf_export: bool = True


FREE = Plan("free", resumes=3, monthly_interviews=3, monthly_ai=10, monthly_targets=2, jd_ocr=False)
PLUS = Plan("plus", resumes=None, monthly_interviews=None, monthly_ai=200, monthly_targets=None, jd_ocr=True)


def active_subscription(db: Session, user_id: int) -> BillingSubscription | None:
    """始终优先选择有效订阅，忽略其他已取消或待付款记录。"""
    return (
        db.query(BillingSubscription)
        .filter(BillingSubscription.user_id == user_id, BillingSubscription.status == "ACTIVE")
        .order_by(BillingSubscription.id.desc())
        .first()
    )


def user_plan(db: Session, user_id: int) -> Plan:
    """从本地订阅状态解析当前权益。"""
    subscription = active_subscription(db, user_id)
    if subscription and subscription.provider == "creem":
        return PLUS if paid_period(subscription) else FREE
    if subscription and not current_payment_refunded(db, subscription):
        return PLUS
    return FREE


def _usage(limit: int | None, used: int) -> dict[str, int | None]:
    """保留实际计数，超出额度时剩余量不为负。"""
    return {"limit": limit, "used": used, "remaining": None if limit is None else max(0, limit - used)}


def _monthly_usage(db: Session, user_id: int, feature: str):
    """按 UTC 自然月读取用户流水。"""
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return db.query(BillingUsage).filter(
        BillingUsage.user_id == user_id, BillingUsage.feature == feature,
        BillingUsage.created_at >= start, BillingUsage.created_at <= now,
    )


def reserve_interview(db: Session, user_id: int) -> None:
    """新建和重练共用月额度，随新场次一起提交。"""
    limit = _locked_plan(db, user_id).monthly_interviews
    if limit is not None and _monthly_usage(db, user_id, "monthly_interviews").count() >= limit:
        raise HTTPException(status_code=402, detail="monthly_interviews")
    db.add(BillingUsage(user_id=user_id, feature="monthly_interviews"))


def _targets(db: Session, user_id: int):
    """相同岗位多次对话只占一个岗位名额。"""
    return _monthly_usage(db, user_id, "monthly_ai").filter(
        BillingUsage.target.isnot(None)
    ).with_entities(BillingUsage.target).distinct()


def reserve_agent_message(db: Session, user_id: int, resume_id: int, request_id: str | None = None, first_message: str | None = None) -> int:
    """新请求在推理前预占一次，确认、断线回放不重复计费。"""
    plan = _locked_plan(db, user_id)
    resume = db.query(Resume).filter(Resume.id == resume_id, Resume.owner_id == user_id).first()
    if resume is None:
        raise HTTPException(status_code=404, detail="Resume not found")
    key = sha256(f"{user_id}:{resume_id}:{request_id}".encode()).hexdigest() if request_id else None
    if key and db.query(BillingUsage).filter_by(request_key=key).first():
        raise HTTPException(409, "analysis_already_requested")
    if _monthly_usage(db, user_id, "monthly_ai").count() >= plan.monthly_ai:
        detail = "monthly_ai" if plan.name == "free" else "plus_ai"
        raise HTTPException(status_code=402, detail=detail)
    application = (resume.content or {}).get("job_application") or {}
    jd = " ".join(str(application.get("jd_text") or "").split())
    target = sha256(jd.encode()).hexdigest() if jd else None
    if target and plan.monthly_targets is not None:
        previous = {row[0] for row in _targets(db, user_id)}
        if target not in previous and len(previous) >= plan.monthly_targets:
            raise HTTPException(status_code=402, detail="monthly_targets")
    usage = BillingUsage(user_id=user_id, feature="monthly_ai", target=target, request_key=key)
    db.add(usage)
    if first_message:
        db.add(ResumeChatMessage(resume_id=resume_id, role="user", content=first_message))
    db.flush()
    usage_id = usage.id
    db.commit()
    return usage_id


def release_agent_message(db: Session, usage_id: int) -> None:
    """模型返回失败时退回本次用量，不影响并发请求。"""
    db.rollback()
    db.query(BillingUsage).filter(BillingUsage.id == usage_id).delete()
    db.commit()


def get_entitlements(db: Session, user_id: int) -> dict[str, object]:
    """读取当前套餐、简历存量和月用量。"""
    plan = user_plan(db, user_id)
    used = db.query(Resume.id).filter(Resume.owner_id == user_id).count()
    interviews = _monthly_usage(db, user_id, "monthly_interviews").count()
    return {
        "plan": plan.name,
        "is_paid": plan.name == "plus",
        "entitlements": {
            "resumes": _usage(plan.resumes, used),
            "monthly_interviews": _usage(plan.monthly_interviews, interviews),
            "monthly_ai": _usage(plan.monthly_ai, _monthly_usage(db, user_id, "monthly_ai").count()),
            "monthly_targets": _usage(plan.monthly_targets, _targets(db, user_id).count()),
            "jd_ocr": plan.jd_ocr,
            "pdf_export": plan.pdf_export,
        },
    }


def _locked_plan(db: Session, user_id: int) -> Plan:
    """同一用户的写请求串行计数，锁随业务写入一起提交或回滚。"""
    db.query(User.id).filter(User.id == user_id).with_for_update().one()
    return user_plan(db, user_id)


def require_resume_slot(db: Session, user_id: int) -> None:
    """仅限制新增，已有简历不受降级影响。"""
    limit = _locked_plan(db, user_id).resumes
    if limit is not None and db.query(Resume.id).filter(Resume.owner_id == user_id).count() >= limit:
        raise HTTPException(status_code=402, detail="resumes")
