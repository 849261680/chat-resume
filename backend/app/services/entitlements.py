"""统一套餐权益与当前用量，仅 JD 图片识别沿用已有的强制检查。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.orm import Session

from app.models.billing import BillingSubscription
from app.models.interview import InterviewSession
from app.models.resume import Resume
from app.services.paypal_payments import current_payment_refunded


@dataclass(frozen=True)
class Plan:
    """数量为 None 时不限量。"""

    name: Literal["free", "plus"]
    resumes: int | None
    monthly_interviews: int | None
    jd_ocr: bool
    pdf_export: bool = True


FREE = Plan("free", resumes=3, monthly_interviews=3, jd_ocr=False)
PLUS = Plan("plus", resumes=None, monthly_interviews=None, jd_ocr=True)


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
    if subscription and not current_payment_refunded(db, subscription):
        return PLUS
    return FREE


def _usage(limit: int | None, used: int) -> dict[str, int | None]:
    """保留实际计数，超出额度时剩余量不为负。"""
    return {"limit": limit, "used": used, "remaining": None if limit is None else max(0, limit - used)}


def get_entitlements(db: Session, user_id: int) -> dict[str, object]:
    """按用户查询简历总数和 UTC 自然月内完成的面试数。"""
    plan = user_plan(db, user_id)
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = db.query(Resume.id).filter(Resume.owner_id == user_id).count()
    interviews = db.query(InterviewSession.id).filter(
        InterviewSession.user_id == user_id,
        InterviewSession.status == "completed",
        InterviewSession.ended_at >= start,
        InterviewSession.ended_at <= now,
    ).count()
    return {
        "plan": plan.name,
        "is_paid": plan.name == "plus",
        "entitlements": {
            "resumes": _usage(plan.resumes, used),
            "monthly_interviews": _usage(plan.monthly_interviews, interviews),
            "jd_ocr": plan.jd_ocr,
            "pdf_export": plan.pdf_export,
        },
    }
