"""Posting payments to accounts. Matching uses the account reference (BillRefNumber), never the
phone number, because Daraja masks the payer's MSISDN."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Business, Commitment, Payment, Sale, now
from . import accounts, audit
from .notify import notify


def find_sale_by_ref(db: Session, business_id: int, ref: str | None) -> Sale | None:
    ref = accounts.normalize_ref(ref)
    if not ref:
        return None
    return db.scalar(select(Sale).where(Sale.business_id == business_id, Sale.account_ref == ref,
                                        Sale.status != "cancelled"))


def record_payment(db: Session, business: Business, *, trans_id: str, amount, bill_ref: str | None,
                   trans_time: dt.datetime | None = None, msisdn_masked=None, payer_name=None, source="mpesa",
                   raw=None, sale: Sale | None = None, user=None) -> tuple[Payment, bool]:
    """Idempotent on trans_id. Returns (payment, created)."""
    existing = db.scalar(select(Payment).where(Payment.trans_id == trans_id))
    if existing:
        return existing, False
    amount = accounts.q(amount)
    if amount <= 0:
        raise ValueError("amount must be positive")
    sale = sale or find_sale_by_ref(db, business.id, bill_ref)
    p = Payment(business_id=business.id, trans_id=trans_id, amount=amount, bill_ref=bill_ref,
                msisdn_masked=msisdn_masked, payer_name=payer_name, trans_time=trans_time or now(),
                source=source, raw=raw, sale=sale, status="matched" if sale else "unmatched",
                allocated_by=getattr(user, "id", None))
    db.add(p)
    db.flush()
    audit.log(db, business.id, "payment.record", "payment", p.id,
              {"trans_id": trans_id, "amount": amount, "ref": bill_ref, "matched": bool(sale)},
              user=user, actor=None if user else source)
    if sale:
        post_to_sale(db, p, sale)
    else:
        notify(db, business.id, "unmatched_payment",
               f"Payment {trans_id} of KES {amount:,.0f} (ref '{bill_ref or '-'}') could not be matched. Allocate it.",
               priority=2, link="/payments/unmatched")
    return p, True


def post_to_sale(db: Session, payment: Payment, sale: Sale):
    first = len([x for x in sale.payments if x.id != payment.id and x.status in ("matched", "allocated")]) == 0
    summary = accounts.refresh_status(db, sale, actor="payments")
    if first:
        from .customers import handle_first_payment
        handle_first_payment(db, sale)
    check_commitments_on_payment(db, sale)
    return summary


def allocate_unmatched(db: Session, payment: Payment, sale: Sale, user) -> None:
    if payment.status != "unmatched":
        raise ValueError("Payment is not in the unmatched queue")
    if sale.business_id != payment.business_id:
        raise ValueError("Wrong business")
    payment.sale = sale
    payment.status = "allocated"
    payment.allocated_by = user.id
    audit.log(db, payment.business_id, "payment.allocate", "payment", payment.id,
              {"sale_id": sale.id, "ref": sale.account_ref}, user=user)
    post_to_sale(db, payment, sale)


def paid_since(db: Session, c: Commitment) -> Decimal:
    """New money counted against a commitment."""
    if c.sale_id:
        sale = db.get(Sale, c.sale_id)
        return accounts.total_paid(sale) - accounts.q(c.baseline_paid)
    # Prospect commitment (e.g. a deposit after a site visit): any payment on the customer's sales since it was made
    rows = db.scalars(select(Payment).join(Sale).where(Sale.customer_id == c.customer_id,
                                                        Payment.status.in_(("matched", "allocated")),
                                                        Payment.trans_time >= c.created_at)).all()
    return accounts.q(sum((Decimal(p.amount) for p in rows), Decimal(0)))


def check_commitments_on_payment(db: Session, sale: Sale):
    pending = db.scalars(select(Commitment).where(Commitment.customer_id == sale.customer_id,
                                                  Commitment.status.in_(("pending", "missed")))).all()
    for c in pending:
        if c.sale_id not in (None, sale.id):
            continue
        if paid_since(db, c) >= accounts.q(c.amount):
            prev = c.status
            c.status = "fulfilled"
            c.checked_at = now()
            audit.log(db, c.business_id, "commitment.fulfilled", "commitment", c.id, {"was": prev}, actor="payments")
