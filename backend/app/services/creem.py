"""Creem hosted checkout and subscription API. Never send credentials to a caller-supplied URL."""
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import HTTPException

from app.infra.config import settings
from app.models.billing import BillingSubscription


def mode() -> str:
    """Keep test payments out of deployed accounts and require complete server credentials."""
    test = settings.CREEM_MODE == "test"
    if settings.CREEM_MODE == "off" or (test and settings.deployed):
        raise HTTPException(503, "creem_unavailable")
    if not (settings.CREEM_API_KEY and settings.CREEM_WEBHOOK_SECRET and settings.CREEM_PRODUCT_ID):
        raise HTTPException(503, "creem_unavailable")
    return "test" if test else "prod"


def identifier(value: Any) -> str:
    """Accept both expanded resources and IDs without allowing arbitrary path components."""
    result = value.get("id") if isinstance(value, dict) else value
    if not isinstance(result, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", result):
        raise HTTPException(502, "creem_invalid_id")
    return result


async def request(path: str, *, body: dict | None = None, params: dict | None = None) -> dict:
    """Call the selected API without exposing upstream responses or secrets in error messages."""
    host = "test-api.creem.io" if mode() == "test" else "api.creem.io"
    async with httpx.AsyncClient(timeout=12, headers={"x-api-key": settings.CREEM_API_KEY}) as client:
        try:
            response = await client.request("POST" if body is not None else "GET",
                                            f"https://{host}/v1/{path}", params=params, json=body)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "creem_request_failed") from None
    if not isinstance(result, dict) or result.get("mode") != mode():
        raise HTTPException(502, "creem_invalid_response")
    return result


async def plan() -> dict[str, str]:
    """Quote only the configured active, recurring monthly USD product."""
    mode()
    pid = identifier(settings.CREEM_PRODUCT_ID)
    data = await request(f"products/{pid}")
    expected = {"id": pid, "currency": "USD", "billing_type": "recurring",
                "billing_period": "every-month", "status": "active"}
    cents = data.get("price")
    if not expected.items() <= data.items() or type(cents) is not int or cents <= 0:
        raise HTTPException(502, "creem_invalid_plan")
    return {"price": f"{cents // 100}.{cents % 100:02}", "currency_code": "USD", "interval": "MONTH"}


def checkout_url(value: object) -> str:
    """Allow only Creem-hosted redirects for both new and resumed checkouts."""
    from urllib.parse import urlsplit

    if not isinstance(value, str) or not value:
        raise HTTPException(409, "creem_checkout_unavailable")
    try:
        url = urlsplit(value)
    except ValueError:
        raise HTTPException(502, "creem_invalid_checkout") from None
    if url.scheme != "https" or url.netloc not in {"creem.io", "www.creem.io", "checkout.creem.io"}:
        raise HTTPException(502, "creem_invalid_checkout")
    return value


async def new_checkout(reference: str, locale: str) -> dict:
    """Bind the hosted session to a random reference rather than a client-provided user ID."""
    result = await request("checkouts", body={
        "product_id": settings.CREEM_PRODUCT_ID, "request_id": reference,
        "metadata": {"referenceId": reference},
        "success_url": f"{settings.FRONTEND_URL.rstrip('/')}/{locale}/settings?billing=creem",
    })
    checkout_url(result.get("checkout_url"))
    if identifier(result.get("product")) != settings.CREEM_PRODUCT_ID or result.get("request_id") != reference:
        raise HTTPException(502, "creem_checkout_mismatch")
    return result


def paid_period(row: BillingSubscription) -> bool:
    """Fail closed at the paid-through date even if a renewal notification is missing."""
    data = row.raw_payload or {}
    expected = "prod" if settings.deployed else data.get("mode")
    return data.get("mode") == expected and (data.get("until") or 0) > datetime.now(timezone.utc).timestamp()


def full_discount(checkout: dict, data: dict) -> dict | None:
    """Bind the discount to the original order, transaction and price without storing customer data."""
    order = checkout.get("order") or {}
    discount = checkout.get("discount") or {}
    if not isinstance(order, dict) or not isinstance(discount, dict):
        return None
    if not discount.get("id") or not order.get("transaction") or not order.get("id"):
        return None
    if discount.get("type") != "percentage" or discount.get("amount") != 100 or discount.get("duration") != "once":
        return None
    amount = order.get("amount")
    if type(amount) is not int or amount <= 0 or order.get("discount_amount") != amount:
        return None
    if type(order.get("amount_due")) is not int or type(order.get("amount_paid")) is not int:
        return None
    expected = {"status": "paid", "amount_due": 0, "amount_paid": 0, "currency": "USD",
                "product": data["product"], "discount": discount["id"]}
    if not expected.items() <= order.items() or identifier(checkout.get("product")) != data["product"]:
        return None
    return {"order": identifier(order["id"]), "transaction": identifier(order["transaction"]), "amount": amount}


def discounted_status(sub: dict, transaction: dict, previous: dict) -> str:
    """Match the current invoice to the original free order, never to a later renewal."""
    proof = previous.get("full_discount")
    if not proof or sub.get("status") not in {"active", "scheduled_cancel"}:
        return "SUSPENDED"
    expected = {"id": proof["transaction"], "order": proof["order"], "amount": proof["amount"],
                "subscription": sub["id"], "status": "paid", "currency": "USD"}
    if not expected.items() <= transaction.items() or type(transaction.get("period_end")) is not int or transaction["period_end"] <= 0:
        return "SUSPENDED"
    if transaction.get("refunded_amount") or previous.get("blocked_transaction") == transaction["id"]:
        return "REFUNDED"
    return "ACTIVE"


def payment_status(data: dict, transaction: dict, previous: dict) -> str:
    """Use the latest transaction, not the delivery order of webhook notifications."""
    status = data.get("status")
    if status in {"canceled", "expired"}:
        return "CANCELLED" if status == "canceled" else "EXPIRED"
    if status not in {"active", "scheduled_cancel", "past_due"}:
        return "SUSPENDED"
    amount = transaction.get("amount_paid")
    if type(amount) is not int or amount < 0:
        return "SUSPENDED"
    if amount == 0:
        return discounted_status(data, transaction, previous)
    # The catalog is USD, but the actual charge can be in the buyer’s local currency.
    if not transaction.get("id") or not transaction.get("currency"):
        return "SUSPENDED"
    if previous.get("blocked_transaction") == transaction["id"] or (transaction.get("refunded_amount") or 0) >= amount:
        return "REFUNDED"
    if transaction.get("status") not in {"paid", "partially_refunded"}:
        return "SUSPENDED"
    return "ACTIVE"


async def retrieve_checkout(row: BillingSubscription, data: dict) -> dict:
    """Bind a fresh provider response to this account's original checkout."""
    key = row.provider_subscription_id
    result = await request("checkouts", params={"checkout_id": key})
    if result.get("id") != key or result.get("request_id") != data.get("reference") or not data.get("reference"):
        raise HTTPException(502, "creem_checkout_mismatch")
    return result


async def resume_checkout(row: BillingSubscription, data: dict) -> str:
    """Never recreate a paused order or return a link while payment is in flight."""
    result = await retrieve_checkout(row, data)
    if identifier(result.get("product")) != data["product"]:
        raise HTTPException(502, "creem_checkout_mismatch")
    order = result.get("order")
    if result.get("status") != "pending" or result.get("subscription") is not None:
        raise HTTPException(409, "subscription_updated")
    if order is not None and (not isinstance(order, dict) or order.get("status") != "pending"
                              or order.get("amount_paid") or order.get("transaction")):
        raise HTTPException(409, "creem_checkout_unavailable")
    return checkout_url(result.get("checkout_url") or data.get("approval_url"))


async def checkout_subscription(row: BillingSubscription, data: dict) -> str | None:
    """Verify the actual hosted checkout before linking a provider subscription to this account."""
    result = await retrieve_checkout(row, data)
    if result.get("status") == "expired":
        row.status = "EXPIRED"
        data.pop("approval_url", None)
        row.raw_payload = data
    if result.get("status") != "completed":
        return None
    proof = full_discount(result, data)
    if proof:
        data["full_discount"] = proof
    return identifier(result.get("subscription"))


async def refresh(row: BillingSubscription, blocked: str | None = None) -> None:
    """Re-read Creem under the subscription lock and retain no buyer details."""
    if row.status in {"CANCELLED", "EXPIRED"}:
        return
    data = dict(row.raw_payload or {})
    if data.get("mode") != mode():
        raise HTTPException(409, "creem_environment_mismatch")
    key = row.provider_subscription_id
    if row.status == "APPROVAL_PENDING":
        key = await checkout_subscription(row, data)
        if not key:
            return
    sub = await request("subscriptions", params={"subscription_id": key})
    if sub.get("id") != key or identifier(sub.get("product")) != data["product"]:
        raise HTTPException(502, "creem_subscription_mismatch")
    transaction = sub.get("last_transaction") or {}
    if blocked and blocked == transaction.get("id"):
        data["blocked_transaction"] = blocked
    row.status = payment_status(sub, transaction, data)
    if row.status == "REFUNDED":
        data["blocked_transaction"] = transaction["id"]
    if row.status == "ACTIVE":
        until = period_end(sub, transaction)
        if transaction["amount_paid"] == 0:
            until = min(until, data.setdefault("discount_until", until))
        else:
            data.pop("full_discount", None)
        data["until"] = until
    data.pop("approval_url", None)
    data["scheduled_cancel"] = sub.get("status") == "scheduled_cancel"
    row.provider_subscription_id = key
    row.raw_payload = data


def period_end(sub: dict, transaction: dict) -> float:
    """Limit access to the paid transaction period, including during failed renewals."""
    try:
        end = datetime.fromisoformat(sub["current_period_end_date"].replace("Z", "+00:00"))
        return min(end.timestamp(), (transaction.get("period_end") or end.timestamp() * 1000) / 1000)
    except (ValueError, TypeError, AttributeError, KeyError):
        raise HTTPException(502, "creem_invalid_period") from None
