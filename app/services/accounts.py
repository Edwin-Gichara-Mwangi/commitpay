"""Deterministic balance, arrears and clearance rules. The AI engine never calls into here to
change data; only payments, staff actions and these rules do."""
from __future__ import annotations

import datetime as dt
import secrets
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Installment, Plot, Reminder, Sale, now
from . import audit
from .notify import notify
from .schedule import build_schedule

ZERO = Decimal("0")
CENT = Decimal("0.01")

# Characters that are hard to confuse when typed into the M-Pesa "Account number" field
_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def q(v) -> Decimal:
    return Decimal(v or 0).quantize(CENT)


def normalize_ref(ref: str | None) -> str:
    return "".join(ch for ch in (ref or "").upper() if ch.isalnum())


def generate_account_ref(db: Session, project_code: str, plot_number: str) -> str:
    """Short, unique reference, e.g. ``KTL12X7``: project code + plot number + 2 random check chars."""
    base = normalize_ref(project_code)[:4] + normalize_ref(plot_number)[:6]
    for _ in range(50):
        ref = (base + "".join(secrets.choice(_REF_ALPHABET) for _ in range(2)))[:12]
        if not db.scalar(select(Sale.id).where(Sale.account_ref == ref)):
            return ref
    raise RuntimeError("could not generate a unique account reference")


@dataclass
class InstalmentState:
    installment: Installment
    paid: Decimal
    outstanding: Decimal

    @property
    def is_paid(self) -> bool:
        return self.outstanding <= 0


@dataclass
class AccountSummary:
    sale: Sale
    as_of: dt.date
    total_due: Decimal
    total_paid: Decimal
    balance: Decimal
    due_to_date: Decimal
    arrears: Decimal
    status: str  # cleared | overpaid | partial | below_min_deposit | unpaid
    overpaid_by: Decimal
    deposit_met: bool
    next_due: InstalmentState | None
    oldest_overdue: InstalmentState | None
    days_overdue: int
    instalments: list[InstalmentState] = field(default_factory=list)

    @property
    def status_label(self) -> str:
        return {"cleared": "Fully paid", "overpaid": "Overpaid", "partial": "Partially paid",
                "below_min_deposit": "Below minimum deposit", "unpaid": "No payment yet"}[self.status]


def total_paid(sale: Sale) -> Decimal:
    return q(sum((Decimal(p.amount) for p in sale.payments if p.status in ("matched", "allocated")), ZERO))


def summarize(sale: Sale, as_of: dt.date | None = None) -> AccountSummary:
    as_of = as_of or dt.date.today()
    paid = total_paid(sale)
    price = q(sale.price)
    # Waterfall: payments cover instalments in due-date order
    remaining = paid
    states = []
    for inst in sorted(sale.installments, key=lambda i: (i.due_date, i.seq)):
        amt = q(inst.amount)
        cover = min(amt, remaining)
        remaining -= cover
        states.append(InstalmentState(inst, cover, amt - cover))
    due_to_date = q(sum((q(s.installment.amount) for s in states if s.installment.due_date <= as_of), ZERO))
    arrears = max(ZERO, due_to_date - paid)
    if paid == price:
        status = "cleared"
    elif paid > price:
        status = "overpaid"
    elif paid == 0:
        status = "unpaid"
    elif paid < q(sale.min_deposit):
        status = "below_min_deposit"
    else:
        status = "partial"
    unpaid = [s for s in states if not s.is_paid]
    overdue = [s for s in unpaid if s.installment.due_date < as_of]
    oldest = overdue[0] if overdue else None
    upcoming = [s for s in unpaid if s.installment.due_date >= as_of]
    return AccountSummary(
        sale=sale, as_of=as_of, total_due=price, total_paid=paid, balance=max(ZERO, price - paid),
        due_to_date=due_to_date, arrears=arrears, status=status, overpaid_by=max(ZERO, paid - price),
        deposit_met=paid >= q(sale.min_deposit), next_due=upcoming[0] if upcoming else (unpaid[0] if unpaid else None),
        oldest_overdue=oldest, days_overdue=(as_of - oldest.installment.due_date).days if oldest else 0,
        instalments=states)


def create_sale(db: Session, *, business_id: int, customer, plot: Plot, plan, start_date: dt.date,
                price: Decimal | None = None, deposit: Decimal | None = None, inquiry=None, user=None) -> Sale:
    if plot.status == "sold":
        raise ValueError("This plot is already sold")
    price = q(price if price is not None else plan.price_for(plot))
    min_dep = q(plan.min_deposit_for(price))
    deposit = q(deposit if deposit is not None and plan.kind != "milestones" else min_dep)
    if deposit < min_dep and plan.months > 0:
        raise ValueError(f"Deposit is below the plan minimum of KES {min_dep:,.0f}")
    sale = Sale(business_id=business_id, customer=customer, plot=plot, plan=plan, price=price,
                min_deposit=min_dep, start_date=start_date,
                inquiry_id=inquiry.id if inquiry else None,
                account_ref=generate_account_ref(db, plot.project.code, plot.number))
    from .schedule import build_milestones
    rows = (build_milestones(price, plan.milestones, start_date) if plan.kind == "milestones"
            else build_schedule(price, deposit, plan.months, start_date))
    for row in rows:
        sale.installments.append(Installment(business_id=business_id, **row))
    plot.status = "reserved"
    db.add(sale)
    db.flush()
    if inquiry is not None:
        inquiry.plot_id = plot.id
        inquiry.plan_id = plan.id
        inquiry.converted_sale_id = sale.id  # link; inquiry closes when the first payment is recorded
    audit.log(db, business_id, "sale.create", "sale", sale.id,
              {"ref": sale.account_ref, "price": price, "deposit": deposit, "months": plan.months}, user=user)
    from .automation import plan_reminders_for_sale
    plan_reminders_for_sale(db, sale)
    return sale


def cancel_pending_reminders(db: Session, sale: Sale, reason: str):
    for r in db.scalars(select(Reminder).where(Reminder.sale_id == sale.id, Reminder.status == "scheduled")):
        r.status = "cancelled"
        r.skip_reason = reason


def refresh_status(db: Session, sale: Sale, actor: str = "system") -> AccountSummary:
    """Recalculate after any payment change and apply the cleared / overpaid rules."""
    db.flush()
    db.refresh(sale)
    s = summarize(sale)
    old = sale.status
    if sale.status == "cancelled":
        return s
    if s.status == "cleared":
        sale.status = "cleared"
        sale.cleared_at = sale.cleared_at or now()
        sale.plot.status = "sold"
        cancel_pending_reminders(db, sale, "account cleared")
    elif s.status == "overpaid":
        sale.status = "overpaid"
        sale.plot.status = "sold"
        cancel_pending_reminders(db, sale, "account overpaid")
        if old != "overpaid":
            notify(db, sale.business_id, "overpaid",
                   f"{sale.customer.name} ({sale.account_ref}) has overpaid by KES {s.overpaid_by:,.2f}. "
                   "Arrange a refund or credit.", priority=1, link=f"/sales/{sale.id}")
    else:
        sale.status = "active"
        if s.deposit_met and sale.plot.status == "available":
            sale.plot.status = "reserved"
    if old != sale.status:
        audit.log(db, sale.business_id, "sale.status", "sale", sale.id, {"from": old, "to": sale.status}, actor=actor)
    return s


def verify_clearance(sale: Sale) -> dict:
    """Answer a customer's 'I have cleared my balance' claim by comparing recorded payments to the amount due."""
    s = summarize(sale)
    if s.total_paid == s.total_due:
        return {"result": "cleared", "paid": s.total_paid, "due": s.total_due, "balance": ZERO,
                "message": f"Confirmed: KES {s.total_paid:,.0f} of KES {s.total_due:,.0f} paid. Account cleared."}
    if s.total_paid > s.total_due:
        return {"result": "overpaid", "paid": s.total_paid, "due": s.total_due, "overpaid_by": s.overpaid_by,
                "message": f"Overpaid: KES {s.total_paid:,.0f} received against KES {s.total_due:,.0f} "
                           f"(KES {s.overpaid_by:,.0f} over). Administrator notified."}
    return {"result": "open", "paid": s.total_paid, "due": s.total_due, "balance": s.balance,
            "message": f"Not cleared: KES {s.total_paid:,.0f} of KES {s.total_due:,.0f} recorded; "
                       f"KES {s.balance:,.0f} remains. Follow-up continues."}
