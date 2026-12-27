"""Recheck open subscriptions even when a customer never returns from checkout."""
import asyncio
import logging
import time
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.entrypoints.http.billing import sync_paypal_subscription
from app.infra.config import settings
from app.models.billing import BillingSubscription
from app.services import creem
from app.runtime import operations

logger = logging.getLogger(__name__)
_BATCH = 20


async def _sync_one(db: Session, row_id: int) -> None:
    """Skip concurrent webhooks and never reopen a terminal subscription."""
    row = db.get(BillingSubscription, row_id)
    if not row or row.status in {"CANCELLED", "EXPIRED"}:
        return
    if row.provider == "paypal":
        # Limit checks for unresolved PayPal references. Manual sync remains available.
        missing_at = (row.raw_payload or {}).get("lookup_missing_at")
        if row.status == "APPROVAL_PENDING" and isinstance(missing_at, int) and time.time() - missing_at < 3600:
            return
        await sync_paypal_subscription(row.provider_subscription_id, {"id": row.user_id}, db)
    elif row.provider == "creem" and (row.raw_payload or {}).get("mode") == creem.mode():
        before = (row.status, row.provider_subscription_id, row.raw_payload)
        db.expunge(row)
        db.rollback()
        await creem.refresh(row)
        current = db.query(BillingSubscription).filter_by(id=row_id).with_for_update(skip_locked=True).first()
        if current and (current.status, current.provider_subscription_id, current.raw_payload) == before:
            current.status = row.status
            current.provider_subscription_id = row.provider_subscription_id
            current.raw_payload = row.raw_payload
            db.commit()


async def _sync_order(factory: Callable[[], Session], row_id: int) -> None:
    """Use one transaction per order and roll it back on timeout."""
    with factory() as db:
        await _sync_one(db, row_id)


async def reconcile_batch(factory: Callable[[], Session], cursor: int) -> int:
    """Advance past failures so one broken order cannot starve later accounts."""
    with factory() as db:
        model = BillingSubscription
        ids = db.query(model.id).filter(
            model.id > cursor, model.status.notin_(["CANCELLED", "EXPIRED"]),
        ).order_by(model.id).limit(_BATCH).all()
    for (row_id,) in ids:
        try:
            async with asyncio.timeout(25):
                await _sync_order(factory, row_id)
        except Exception as exc:
            operations.report("sync")
            logger.warning("billing.reconcile.failed row=%s error=%s", row_id, type(exc).__name__)
    return ids[-1][0] if len(ids) == _BATCH else 0


async def payment_loop(factory: Callable[[], Session]) -> None:
    """Run a bounded scan in deployed environments only."""
    cursor = 0
    while settings.deployed:
        await asyncio.sleep(30 if cursor else 300)
        try:
            cursor = await reconcile_batch(factory, cursor)
            operations.scanned()
        except Exception as exc:
            logger.error("billing.reconcile.scan_failed error=%s", type(exc).__name__)
