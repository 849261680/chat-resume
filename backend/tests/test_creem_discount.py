"""Ensure only verified single-use first invoices can grant free Plus access."""
import pytest

from app.services.creem import full_discount, payment_status


@pytest.mark.parametrize("changes", [
    {"amount_due": None}, {"amount_paid": False}, {"amount_paid": 1},
    {"discount_amount": 900}, {"discount": "another"}, {"product": "other"},
    {"status": "pending"}, {"transaction": None}, {"amount": 0, "discount_amount": 0},
])
def test_reject_invalid_discount_order(changes):
    """Neither an unverified discount nor an incomplete order is evidence of payment."""
    order = {"id": "ord", "product": "plus", "amount": 1000, "discount_amount": 1000, "discount": "dis",
             "currency": "USD", "amount_due": 0, "amount_paid": 0, "transaction": "tx", "status": "paid"}
    discount = {"id": "dis", "type": "percentage", "amount": 100, "duration": "once"}
    checkout = {"order": {**order, **changes}, "product": "plus", "discount": discount}
    assert full_discount(checkout, {"product": "plus"}) is None


@pytest.mark.parametrize("changes", [
    {"status": "failed"}, {"amount_paid": None}, {"amount_paid": False}, {"order": "another"},
    {"subscription": "other"}, {"period_end": None}, {"refunded_amount": 1},
])
def test_reject_unverified_zero_invoice(changes):
    """A valid first order cannot legitimize a missing, refunded or mismatched transaction."""
    proof = {"full_discount": {"order": "ord", "transaction": "tx", "amount": 1000}}
    sub = {"id": "sub", "status": "active"}
    tx = {"id": "tx", "order": "ord", "amount": 1000, "amount_paid": 0, "currency": "USD",
          "subscription": "sub", "status": "paid", "period_end": 4070908800000}
    assert payment_status(sub, tx, {}) == "SUSPENDED"
    assert payment_status(sub, {**tx, **changes}, proof) != "ACTIVE"


def test_explicit_zero_refund_blocks_only_its_invoice():
    """A signed successful zero refund blocks the matching invoice before API reads catch up."""
    from app.entrypoints.http.creem import blocked_payment

    event = {"status": "succeeded", "transaction": {"id": "tx", "amount_paid": 0}}
    assert blocked_payment("refund.created", event) == "tx"
    assert blocked_payment("refund.created", {**event, "status": "pending"}) is None
    assert blocked_payment("refund.created", {"status": "succeeded", "transaction": {"id": "tx"}}) is None
