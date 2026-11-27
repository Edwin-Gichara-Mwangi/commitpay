"""Subscription billing: monthly plans with a messaging allowance priced to cover per-message costs.

Prices are placeholders to be set from the pricing interviews with target firms (see the project abstract).
A business starts on a 30-day trial. Each period is invoiced in arrears: the plan fee plus any messages sent
beyond the allowance at the plan's overage price. If an invoice is more than ``GRACE_DAYS`` past due, automated
messaging pauses (payment receipts and staff replies continue); everything else keeps working.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Business, Invoice, Message, User, now
from . import audit
from .notify import notify


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    monthly_fee: Decimal
    messages: int        # included messages per month (WhatsApp + SMS)
    overage: Decimal     # KES per message beyond the allowance
    max_users: int
    autonomy: bool       # confidence-based autonomy available


PLANS = {
    "trial": Plan("trial", "Trial (30 days)", Decimal(0), 200, Decimal(0), 3, True),
    "starter": Plan("starter", "Starter", Decimal(3000), 500, Decimal("1.50"), 3, False),
    "growth": Plan("growth", "Growth", Decimal(7500), 1500, Decimal("1.30"), 8, True),
    "pro": Plan("pro", "Pro", Decimal(18000), 5000, Decimal("1.10"), 25, True),
}
TRIAL_DAYS = 30
GRACE_DAYS = 7
PAYMENT_TERMS_DAYS = 14
COUNTED = ("sent", "delivered", "read", "simulated")


def plan_of(b: Business) -> Plan:
    return PLANS.get(b.plan_code or "trial", PLANS["trial"])


def start_trial(b: Business):
    b.plan_code = "trial"
    b.trial_ends_at = now() + dt.timedelta(days=TRIAL_DAYS)
    b.period_start, b.period_end = now(), b.trial_ends_at


def ensure_period(b: Business):
    if not b.period_start:  # businesses created before billing existed
        start_trial(b)


def messages_used(db: Session, b: Business, start=None, end=None) -> int:
    ensure_period(b)
    start, end = start or b.period_start, end or now()
    return db.scalar(select(func.count(Message.id)).where(
        Message.business_id == b.id, Message.direction == "out", Message.status.in_(COUNTED),
        Message.at >= start, Message.at < end)) or 0


def usage(db: Session, b: Business) -> dict:
    p = plan_of(b)
    used = messages_used(db, b)
    over = max(0, used - p.messages)
    return {"plan": p, "used": used, "included": p.messages, "over": over,
            "overage_fee": (p.overage * over).quantize(Decimal("0.01")),
            "pct": min(100, round(100 * used / p.messages)) if p.messages else 100,
            "period_start": b.period_start, "period_end": b.period_end,
            "users": db.scalar(select(func.count(User.id)).where(User.business_id == b.id, User.active.is_(True)))}


def standing(db: Session, b: Business) -> str:
    """active | trial | trial_ended | suspended"""
    ensure_period(b)
    if b.plan_code == "trial":
        return "trial" if b.trial_ends_at and b.trial_ends_at > now() else "trial_ended"
    overdue = db.scalar(select(Invoice.id).where(Invoice.business_id == b.id, Invoice.status == "open",
                                                 Invoice.due_date < (now() - dt.timedelta(days=GRACE_DAYS)).date()))
    return "suspended" if overdue else "active"


def messaging_block(db: Session, b: Business, template: str | None) -> str | None:
    """Reason automated messages are paused for billing reasons, or None. Receipts always go out."""
    if template == "payment_received":
        return None
    st = standing(db, b)
    if st == "trial_ended":
        return "trial ended: choose a plan to resume automated messages"
    if st == "suspended":
        return "subscription invoice overdue: automated messages paused"
    if st == "trial" and messages_used(db, b) >= PLANS["trial"].messages:
        return "trial message allowance used"
    return None


def can_add_user(db: Session, b: Business) -> bool:
    return usage(db, b)["users"] < plan_of(b).max_users


def choose_plan(db: Session, b: Business, code: str, user) -> None:
    if code not in PLANS or code == "trial":
        raise ValueError("Unknown plan")
    old = b.plan_code
    if old != "trial" and b.period_start and b.period_start < now():
        close_period(db, b, end=now())  # bill the old plan up to today
    b.plan_code = code
    b.period_start = now()
    b.period_end = now() + relativedelta(months=1)
    audit.log(db, b.id, "billing.plan", "business", b.id, {"from": old, "to": code}, user=user)


def _next_number(db: Session) -> str:
    n = (db.scalar(select(func.count(Invoice.id))) or 0) + 1
    return f"CP-{now():%Y%m}-{n:05d}"


def close_period(db: Session, b: Business, end=None) -> Invoice | None:
    """Invoice the current period and start the next one."""
    p = plan_of(b)
    end = end or b.period_end
    if p.code == "trial":
        return None
    used = messages_used(db, b, b.period_start, end)
    over = max(0, used - p.messages)
    over_fee = (p.overage * over).quantize(Decimal("0.01"))
    inv = Invoice(business_id=b.id, number=_next_number(db), plan_code=p.code, period_start=b.period_start,
                  period_end=end, base_fee=p.monthly_fee, messages_used=used, messages_included=p.messages,
                  overage_fee=over_fee, total=p.monthly_fee + over_fee,
                  due_date=(end + dt.timedelta(days=PAYMENT_TERMS_DAYS)).date())
    db.add(inv)
    b.period_start = end
    b.period_end = end + relativedelta(months=1)
    db.flush()
    audit.log(db, b.id, "billing.invoice", "invoice", inv.id, {"number": inv.number, "total": inv.total}, actor="billing")
    notify(db, b.id, "invoice", f"Subscription invoice {inv.number}: KES {inv.total:,.0f} due {inv.due_date:%d %b %Y}.",
           priority=2, link="/billing")
    return inv


def run_billing(db: Session) -> dict:
    out = {"invoiced": 0}
    for b in db.scalars(select(Business)):
        ensure_period(b)
        if b.plan_code != "trial" and b.period_end and b.period_end <= now():
            if close_period(db, b):
                out["invoiced"] += 1
    return out


def mark_paid(db: Session, inv: Invoice, ref: str, user) -> None:
    if inv.status != "open":
        raise ValueError("Invoice is not open")
    inv.status, inv.paid_at, inv.paid_ref = "paid", now(), ref[:60]
    audit.log(db, inv.business_id, "billing.paid", "invoice", inv.id, {"ref": ref}, user=user)


def platform_overview(db: Session) -> list[dict]:
    rows = []
    for b in db.scalars(select(Business).order_by(Business.created_at)):
        u = usage(db, b)
        open_total = db.scalar(select(func.coalesce(func.sum(Invoice.total), 0)).where(
            Invoice.business_id == b.id, Invoice.status == "open")) or 0
        paid = db.scalar(select(func.count(Invoice.id)).where(Invoice.business_id == b.id, Invoice.status == "paid"))
        rows.append({"b": b, "u": u, "standing": standing(db, b), "open": Decimal(open_total), "paid_invoices": paid})
    return rows
