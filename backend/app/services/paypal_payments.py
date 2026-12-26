"""从已验签的 PayPal 交易推导当前账期权益，保持续费协议状态独立。"""
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.billing import BillingSubscription, BillingWebhookEvent


def _amount(amount: dict[str, Any]) -> Decimal:
    """兼容销售金额 total 和累计退款金额 value。"""
    try:
        value = Decimal(str(amount.get("value", amount.get("total"))))
    except InvalidOperation:
        return Decimal(0)
    return value if value.is_finite() and value > 0 else Decimal(0)


def _fully_refunded(db: Session, sale: dict[str, Any]) -> bool:
    """按原交易号匹配已完成的同币种退款，累计金额覆盖整笔才收回。"""
    price = sale.get("amount") or {}
    total = _amount(price)
    if not total or not price.get("currency") or not sale.get("id"):
        return False
    resource = BillingWebhookEvent.raw_payload["resource"]
    refunds = db.query(BillingWebhookEvent).filter(
        BillingWebhookEvent.provider == "paypal",
        BillingWebhookEvent.event_type == "PAYMENT.SALE.REFUNDED",
        resource["sale_id"].as_string() == sale["id"],
        resource["state"].as_string() == "completed",
    )
    for event in refunds:
        refund = (event.raw_payload or {})["resource"]
        amount = refund.get("total_refunded_amount") or refund.get("amount") or {}
        if amount.get("currency") == price["currency"] and _amount(amount) >= total:
            return True
    return False


def _latest_sale(db: Session, subscription_id: str) -> dict[str, Any]:
    """按交易时间排序，旧格式缺少交易时间时回退到通知时间。"""
    payload = BillingWebhookEvent.raw_payload
    resource = payload["resource"]
    timestamp = func.coalesce(resource["create_time"].as_string(), payload["create_time"].as_string())
    sale = db.query(BillingWebhookEvent).filter(
        BillingWebhookEvent.provider == "paypal",
        BillingWebhookEvent.event_type == "PAYMENT.SALE.COMPLETED",
        resource["billing_agreement_id"].as_string() == subscription_id,
        resource["state"].as_string() == "completed",
    ).order_by(timestamp.desc().nulls_last(), BillingWebhookEvent.id.desc()).first()
    return (sale.raw_payload or {}) if sale else {}


def current_payment_refunded(db: Session, subscription: BillingSubscription) -> bool:
    """权益检查只需查询付款与退款，不受暂时扣款失败影响。"""
    if subscription.provider != "paypal":
        return False
    sale = _latest_sale(db, subscription.provider_subscription_id)
    return _fully_refunded(db, sale.get("resource") or {})


def billing_status(db: Session, subscription: BillingSubscription) -> str:
    """仅核对最新付款，旧退款和重复的 ACTIVE 同步都不能覆盖当前权益。"""
    if subscription.provider != "paypal" or subscription.status != "ACTIVE":
        return subscription.status
    sale = _latest_sale(db, subscription.provider_subscription_id)
    payment = sale.get("resource") or {}
    if _fully_refunded(db, payment):
        return "REFUNDED"
    payload = BillingWebhookEvent.raw_payload
    resource = payload["resource"]
    failures = db.query(BillingWebhookEvent.id).filter(
        BillingWebhookEvent.provider == "paypal",
        BillingWebhookEvent.event_type == "BILLING.SUBSCRIPTION.PAYMENT.FAILED",
        resource["id"].as_string() == subscription.provider_subscription_id,
    )
    paid_at = payment.get("create_time") or sale.get("create_time")
    if paid_at:
        failures = failures.filter(payload["create_time"].as_string() > paid_at)
    return "PAYMENT_FAILED" if failures.first() else subscription.status
