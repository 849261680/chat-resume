"""Creem subscription routes for the shared Plus plan."""
import hmac
import json
import logging
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.entrypoints.http.billing import DisplayedPrice, check_checkout_intent, open_subscription
from app.entrypoints.http.deps import get_current_user
from app.infra.config import settings
from app.infra.database import get_db
from app.models.billing import BillingSubscription, BillingWebhookEvent
from app.services import creem
from app.services.auth.account_deletion import locked_account

logger = logging.getLogger(__name__)
router = APIRouter()


class Quote(DisplayedPrice):
    """A price confirmation with a fixed set of allowed return locales."""
    locale: Literal["en", "zh"]
    restore: bool = False


@router.get("/plan")
async def public_plan():
    """Expose a verified price only when configured."""
    if settings.CREEM_MODE == "off":
        return {"enabled": False}
    return await creem.plan()


@router.post("/subscriptions")
async def checkout(quote: Quote, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Serialize against PayPal checkout, duplicate clicks and account deletion."""
    plan = await creem.plan()
    if quote.price != plan["price"] or quote.currency_code != plan["currency_code"]:
        raise HTTPException(409, "price_changed")
    uid = locked_account(db, current_user["id"]).id
    existing = open_subscription(db, uid)
    if quote.restore:
        if not quote.resume_id or not existing or existing.provider_subscription_id != quote.resume_id:
            raise HTTPException(409, "subscription_updated")
    else:
        check_checkout_intent(existing, quote)
    if existing:
        data = existing.raw_payload or {}
        if existing.provider != "creem" or existing.status != "APPROVAL_PENDING" or data.get("plan") != plan:
            raise HTTPException(409, "subscription_already_open")
        if data.get("mode") != creem.mode() or data.get("product") != settings.CREEM_PRODUCT_ID:
            raise HTTPException(409, "creem_checkout_mismatch")
        url = await creem.resume_checkout(existing, data)
        if data.get("cancel_requested"):
            restored = {**data, "approval_url": url}
            restored.pop("cancel_requested")
            existing.raw_payload = restored
            db.commit()
        return {"approval_url": url}

    reference = uuid4().hex
    result = await creem.new_checkout(reference, quote.locale)
    payload = {"reference": reference, "plan": plan, "mode": creem.mode(),
               "product": settings.CREEM_PRODUCT_ID, "approval_url": result["checkout_url"]}
    db.add(BillingSubscription(provider="creem", user_id=uid, status="APPROVAL_PENDING",
                               provider_subscription_id=creem.identifier(result), raw_payload=payload))
    db.commit()
    return {"approval_url": result["checkout_url"]}


def owned(db: Session, uid: int, key: str) -> BillingSubscription:
    """Lock only an agreement belonging to the authenticated user."""
    row = db.query(BillingSubscription).filter_by(
        user_id=uid, provider="creem", provider_subscription_id=key,
    ).with_for_update().first()
    if not row:
        raise HTTPException(404, "subscription_not_found")
    return row


@router.post("/subscriptions/{key}/sync")
async def sync(key: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Return URLs never grant access. Reconcile only server-side data."""
    row = owned(db, current_user["id"], key)
    await creem.refresh(row)
    db.commit()
    return {"ok": True}


@router.post("/subscriptions/{key}/cancel")
async def cancel(key: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Cancel immediately only after Creem acknowledges the matching agreement."""
    row = owned(db, current_user["id"], key)
    if row.status == "APPROVAL_PENDING":
        # Never cancel a subscription that completed while the buyer was leaving.
        await creem.refresh(row)
        state = row.status
        db.commit()
        if state == "APPROVAL_PENDING":
            raise HTTPException(409, "checkout_pending")
        if state not in {"EXPIRED", "CANCELLED"}:
            raise HTTPException(409, "subscription_updated")
        return {"ok": True, "status": state}
    if row.status not in {"CANCELLED", "EXPIRED"}:
        result = await creem.request(f"subscriptions/{creem.identifier(key)}/cancel",
                                     body={"mode": "immediate", "onExecute": "cancel"})
        if result.get("id") != key or result.get("status") != "canceled":
            raise HTTPException(502, "creem_cancellation_unconfirmed")
        row.status = "CANCELLED"
        db.commit()
    return {"ok": True}


def signed_event(body: bytes, signature: str) -> dict:
    """Verify the unmodified request before decoding or touching account data."""
    creem.mode()
    digest = hmac.digest(settings.CREEM_WEBHOOK_SECRET.encode(), body, "sha256").hex()
    if not hmac.compare_digest(signature.encode(), digest.encode()):
        raise HTTPException(400, "creem_invalid_signature")
    try:
        event = json.loads(body)
    except ValueError:
        raise HTTPException(400, "creem_invalid_event") from None
    if not isinstance(event, dict) or not isinstance(event.get("object"), dict):
        raise HTTPException(400, "creem_invalid_event")
    return event


def event_subscription(db: Session, kind: str, obj: dict) -> BillingSubscription | None:
    """Resolve existing checkouts by opaque reference or an already linked provider ID."""
    resource = obj if kind.startswith("subscription.") or kind == "checkout.completed" else obj.get("subscription")
    if not resource:
        return None
    query = db.query(BillingSubscription).filter_by(provider="creem").with_for_update()
    row = query.filter_by(provider_subscription_id=creem.identifier(resource)).first()
    if row or not isinstance(resource, dict):
        return row
    reference = (resource.get("metadata") or {}).get("referenceId")
    if not reference:
        return None
    return query.filter(BillingSubscription.raw_payload["reference"].as_string() == reference).first()


def blocked_payment(kind: str, obj: dict) -> str | None:
    """A full refund or dispute revokes only its matching charge."""
    transaction = obj.get("transaction") or {}
    if kind == "dispute.created":
        return transaction.get("id")
    if kind != "refund.created" or obj.get("status") != "succeeded":
        return None
    paid = transaction.get("amount_paid")
    if type(paid) is not int or paid < 0:
        return None
    if (transaction.get("refunded_amount") or obj.get("refund_amount") or 0) >= paid:
        return transaction.get("id")
    return None


@router.post("/webhook")
async def webhook(request: Request, db: Session = Depends(get_db)):
    """Serialize per subscription and commit event deduplication together with entitlement changes."""
    event = signed_event(await request.body(), request.headers.get("creem-signature", ""))
    eid = creem.identifier(event)
    kind = str(event.get("eventType", ""))
    obj = event["object"]
    if obj.get("mode") != creem.mode():
        raise HTTPException(400, "creem_wrong_mode")
    if not kind.startswith("subscription.") and kind not in {"checkout.completed", "refund.created", "dispute.created"}:
        return {"ok": True}
    row = event_subscription(db, kind, obj)
    if not row:
        logger.warning("billing.creem.unmatched event_id=%s", eid)
        raise HTTPException(503, "creem_subscription_not_linked")
    if db.query(BillingWebhookEvent).filter_by(provider="creem", event_id=eid).first():
        return {"ok": True}
    await creem.refresh(row, blocked_payment(kind, obj))
    if row.status == "APPROVAL_PENDING":
        raise HTTPException(503, "creem_checkout_processing")
    db.add(BillingWebhookEvent(provider="creem", event_id=eid, event_type=kind))
    db.commit()
    return {"ok": True}
