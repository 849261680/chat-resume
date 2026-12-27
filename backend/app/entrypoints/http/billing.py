"""
账单与支付相关 API 端点。
"""

import logging
import time
import asyncio
from pydantic import BaseModel
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.entrypoints.http.deps import get_current_user
from app.infra.config import settings
from app.infra.database import get_db
from app.models.billing import BillingSubscription
from app.services.auth.account_deletion import locked_account
from app.services.entitlements import active_subscription, get_entitlements
from app.services.creem import paid_period
from app.services.paypal_payments import billing_status
from app.services.billing_webhook_service import PayPalWebhookService
from app.services.paypal_billing_service import (
    PayPalBillingConfigurationError,
    PayPalBillingError,
    PayPalMissingSubscription,
    PayPalBillingService,
)

router = APIRouter()
logger = logging.getLogger(__name__)
_CLOSED = {"EXPIRED", "CANCELLED"}
_plan_lock = asyncio.Lock()
_public_plan: tuple[float, dict[str, str]] | None = None


class DisplayedPrice(BaseModel):
    """The amount shown on the confirmation screen."""
    price: str
    currency_code: str
    resume_id: str | None = None



def _is_subscription_active(status_value: str | None) -> bool:
    """用于判断订阅有效状态。"""
    return str(status_value or "").upper() in {"ACTIVE", "PAYMENT_FAILED", "SCHEDULED_CANCEL"}


def _subscription_status_payload(
    db: Session,
    subscription: BillingSubscription | None,
) -> dict[str, Any]:
    """用于处理订阅状态载荷。"""
    if subscription is None:
        return {
            "provider": None,
            "subscription_id": None,
            "status": "FREE",
            "is_active": False,
        }
    effective = billing_status(db, subscription)
    if subscription.provider == "paypal" and effective == "APPROVAL_PENDING" and (subscription.raw_payload or {}).get("lookup_missing_at"):
        effective = "PAYPAL_REVIEW"
    if subscription.provider == "creem" and effective == "ACTIVE":
        if not paid_period(subscription):
            effective = "SUSPENDED"
        elif (subscription.raw_payload or {}).get("scheduled_cancel"):
            effective = "SCHEDULED_CANCEL"
    return {
        "provider": subscription.provider,
        "subscription_id": subscription.provider_subscription_id,
        "status": effective,
        **({"cancel_requested": True} if effective == "APPROVAL_PENDING"
           and (subscription.raw_payload or {}).get("cancel_requested") else {}),
        "is_active": _is_subscription_active(effective),
    }


def _paypal_checkout_payload(
    subscription: BillingSubscription,
) -> dict[str, str] | None:
    """用于处理PayPal连接取出载荷。"""
    payload = subscription.raw_payload
    if not isinstance(payload, dict) or payload.get("cancel_requested"):
        return None
    approval_url = payload.get("approval_url")
    if not isinstance(approval_url, str) or not approval_url.strip():
        return None
    return {
        "provider": subscription.provider,
        "subscription_id": subscription.provider_subscription_id,
        "status": subscription.status,
        "approval_url": approval_url,
    }


def open_subscription(
    db: Session,
    user_id: int,
) -> BillingSubscription | None:
    """Use the same outstanding agreement guard across both checkout providers."""
    return (
        db.query(BillingSubscription)
        .filter(
            BillingSubscription.user_id == user_id,
            BillingSubscription.status.notin_(_CLOSED),
        )
        .order_by(BillingSubscription.id.desc())
        .first()
    )


def _paypal_subscription_by_provider_id(
    db: Session,
    subscription_id: str,
) -> BillingSubscription | None:
    """用于处理PayPal订阅by提供方标识。"""
    return (
        db.query(BillingSubscription)
        .filter(
            BillingSubscription.provider == "paypal",
            BillingSubscription.provider_subscription_id == subscription_id,
        )
        .first()
    )


def _current_subscription_for_user(
    db: Session,
    user_id: int,
) -> BillingSubscription | None:
    """用于处理当前订阅for用户。"""
    active = active_subscription(db, user_id)
    if active is not None:
        return active

    pending_subscription = (
        db.query(BillingSubscription)
        .filter(
            BillingSubscription.user_id == user_id,
            BillingSubscription.status.notin_(_CLOSED),
        )
        .order_by(BillingSubscription.id.desc())
        .first()
    )
    if pending_subscription is not None:
        return pending_subscription

    return (
        db.query(BillingSubscription)
        .filter(BillingSubscription.user_id == user_id)
        .order_by(BillingSubscription.id.desc())
        .first()
    )


def _paypal_subscription_plan_matches(raw_payload: object) -> bool:
    """用于处理PayPal订阅方案匹配关系。"""
    if not isinstance(raw_payload, dict):
        return False
    plan_id = raw_payload.get("plan_id")
    expected_plan_id = settings.PAYPAL_PLAN_ID.strip()
    return isinstance(plan_id, str) and plan_id.strip() == expected_plan_id

@router.post("/checkout/{provider}/{key}/cancel")
async def cancel_checkout(
    provider: Literal["paypal", "creem"], key: str,
    current_user: dict = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Withdraw the local checkout without releasing a potentially payable hosted link."""
    locked_account(db, current_user["id"])
    row = db.query(BillingSubscription).filter_by(
        user_id=current_user["id"], provider=provider, provider_subscription_id=key,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(404, "subscription_not_found")
    if row.status in _CLOSED:
        return _subscription_status_payload(db, row)
    data = dict(row.raw_payload or {})
    if row.status != "APPROVAL_PENDING" or data.get("lookup_missing_at"):
        raise HTTPException(409, "subscription_updated")
    # Hosted checkout APIs do not guarantee immediate revocation. Keep reconciling
    # payments and prohibit both checkout creation and resume until confirmed closed.
    data.pop("approval_url", None)
    data.pop("links", None)
    row.raw_payload = {**data, "cancel_requested": True}
    db.commit()
    return _subscription_status_payload(db, row)


def check_checkout_intent(existing: BillingSubscription | None, quote: DisplayedPrice) -> None:
    """A stale resume click must never start another order."""
    if quote.resume_id is not None and (not existing or existing.provider_subscription_id != quote.resume_id):
        raise HTTPException(409, "subscription_updated")
    if existing and existing.status == "APPROVAL_PENDING" and (existing.raw_payload or {}).get("cancel_requested"):
        raise HTTPException(409, "checkout_pending")


@router.post("/paypal/subscriptions")
async def create_paypal_subscription(
    quote: DisplayedPrice,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """为当前登录用户创建 PayPal 订阅并返回 PayPal 审批链接。"""
    plan = await _fetch_public_plan()
    if quote.price != plan["price"] or quote.currency_code != plan["currency_code"]:
        raise HTTPException(409, "price_changed")
    # Serialize new checkout with deletion until the pending agreement is recorded.
    locked_account(db, current_user["id"])
    existing_subscription = open_subscription(db, current_user["id"])
    check_checkout_intent(existing_subscription, quote)
    if existing_subscription is not None:
        if existing_subscription.provider != "paypal":
            raise HTTPException(409, "subscription_already_open")
        if existing_subscription.status != "APPROVAL_PENDING":
            raise HTTPException(409, "paypal_subscription_already_active")
        await sync_paypal_subscription(existing_subscription.provider_subscription_id, current_user, db)
        if existing_subscription.status != "APPROVAL_PENDING":
            raise HTTPException(409, "subscription_updated")
        existing_checkout = _paypal_checkout_payload(existing_subscription)
        if existing_checkout is not None:
            return existing_checkout
        raise HTTPException(409, "pending_checkout_unavailable")

    try:
        result = await PayPalBillingService().create_subscription(
            user_id=current_user["id"]
        )
    except PayPalBillingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except PayPalBillingError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    subscription = BillingSubscription(
        user_id=current_user["id"],
        provider=result["provider"],
        provider_subscription_id=result["subscription_id"],
        status=result["status"],
        raw_payload=result,
    )
    db.add(subscription)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        existing_subscription = _paypal_subscription_by_provider_id(
            db, result["subscription_id"]
        )
        if (
            existing_subscription is not None
            and existing_subscription.user_id == current_user["id"]
        ):
            existing_checkout = _paypal_checkout_payload(existing_subscription)
            if existing_checkout is not None:
                return existing_checkout
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="paypal_subscription_already_exists",
        ) from exc
    logger.info(
        "billing.paypal.subscription_created",
        extra={
            "user_id": current_user["id"],
            "provider_subscription_id": result["subscription_id"],
            "paypal_status": result["status"],
        },
    )
    return result


@router.get("/entitlements")
def read_entitlements(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回当前登录用户的套餐及权益，不影响原有订阅状态接口。"""
    return get_entitlements(db, current_user["id"])


@router.get("/status")
async def get_billing_status(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回当前用户的本地订阅状态。"""
    subscription = _current_subscription_for_user(db, current_user["id"])
    return _subscription_status_payload(db, subscription)


@router.get("/paypal/plan")
async def get_paypal_plan():
    """Coalesce anonymous requests without exposing account or plan identifiers."""
    global _public_plan
    async with _plan_lock:
        if _public_plan and time.monotonic() < _public_plan[0]:
            return _public_plan[1]
        plan = await _fetch_public_plan()
        _public_plan = (time.monotonic() + 60, plan)
        return plan


async def _fetch_public_plan() -> dict[str, str]:
    """返回当前 PayPal 计划的真实价格信息。"""
    try:
        plan = await PayPalBillingService().get_plan()
        return {"price": plan["price"], "currency_code": plan["currency_code"], "interval": "MONTH"}
    except PayPalBillingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except PayPalBillingError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/paypal/subscriptions/{subscription_id}/sync")
async def sync_paypal_subscription(
    subscription_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从 PayPal 主动同步当前用户的一条订阅状态。"""
    subscription = (
        db.query(BillingSubscription)
        .filter(
            BillingSubscription.user_id == current_user["id"],
            BillingSubscription.provider == "paypal",
            BillingSubscription.provider_subscription_id == subscription_id,
        )
        .first()
    )
    if subscription is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="paypal_subscription_not_found",
        )

    before = (subscription.status, subscription.last_provider_event_time, subscription.raw_payload)
    try:
        result = await PayPalBillingService().get_subscription(
            subscription_id=subscription_id
        )
    except PayPalMissingSubscription as exc:
        # A delayed lookup cannot overwrite a webhook or release a possibly payable link.
        db.refresh(subscription, with_for_update=True)
        if (subscription.status, subscription.last_provider_event_time, subscription.raw_payload) != before:
            return _subscription_status_payload(db, subscription)
        if subscription.status != "APPROVAL_PENDING":
            raise HTTPException(502, "paypal_subscription_fetch_failed") from exc
        data = dict(subscription.raw_payload or {})
        data.pop("approval_url", None)
        data.pop("links", None)
        data["lookup_missing_at"] = int(time.time())
        subscription.raw_payload = data
        db.commit()
        logger.warning("billing.paypal.pending_lookup_missing")
        return _subscription_status_payload(db, subscription)
    except PayPalBillingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except PayPalBillingError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    raw_payload = result.get("raw_payload")
    if not _paypal_subscription_plan_matches(raw_payload):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="paypal_subscription_plan_mismatch",
        )

    if result.get("subscription_id") != subscription_id:
        raise HTTPException(502, "paypal_subscription_mismatch")
    db.refresh(subscription, with_for_update=True)
    if (subscription.status, subscription.last_provider_event_time, subscription.raw_payload) != before:
        return _subscription_status_payload(db, subscription)
    if subscription.status in _CLOSED or (
        result["status"] == "APPROVAL_PENDING" and subscription.status != "APPROVAL_PENDING"
    ):
        return _subscription_status_payload(db, subscription)
    subscription.status = str(result["status"])
    data = raw_payload if isinstance(raw_payload, dict) else result
    if subscription.status == "APPROVAL_PENDING":
        links = data.get("links") or []
        approval = next((link.get("href") for link in links if isinstance(link, dict)
                         and link.get("rel") == "approve"), None)
        if (subscription.raw_payload or {}).get("cancel_requested"):
            data = {**data, "cancel_requested": True}
            data.pop("links", None)
            data.pop("approval_url", None)
        else:
            data = {**data, "approval_url": approval}
    subscription.raw_payload = data
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    return _subscription_status_payload(db, subscription)


@router.post("/paypal/subscriptions/{subscription_id}/cancel")
async def cancel_paypal_subscription(
    subscription_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消当前用户的一条 PayPal 订阅。"""
    subscription = (
        db.query(BillingSubscription)
        .filter(
            BillingSubscription.user_id == current_user["id"],
            BillingSubscription.provider == "paypal",
            BillingSubscription.provider_subscription_id == subscription_id,
        )
        .first()
    )
    if subscription is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="paypal_subscription_not_found",
        )

    if subscription.status == "APPROVAL_PENDING":
        raise HTTPException(409, "checkout_pending")

    try:
        await PayPalBillingService().cancel_subscription(
            subscription_id=subscription_id
        )
    except PayPalBillingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except PayPalBillingError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    subscription.status = "CANCELLED"
    payload = (
        subscription.raw_payload if isinstance(subscription.raw_payload, dict) else {}
    )
    subscription.raw_payload = {**payload, "status": "CANCELLED"}
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    return _subscription_status_payload(db, subscription)


@router.post("/paypal/webhook")
async def handle_paypal_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """验证并接收 PayPal webhook。"""
    event: dict[str, Any] = await request.json()
    event_type = event.get("event_type")
    logger.info(
        "billing.paypal.webhook_received",
        extra={"paypal_event_type": event_type},
    )
    try:
        await PayPalBillingService().verify_webhook(
            headers=dict(request.headers),
            event=event,
        )
    except PayPalBillingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except PayPalBillingError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return PayPalWebhookService(db).handle_event(event, event_type)
