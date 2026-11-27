"""Dashboard figures and the pilot-evaluation metrics described in the project abstract."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import AIProposal, Business, Commitment, Customer, Message, Payment, Reminder, Sale
from . import accounts, whatsapp
from .inbox import business_today


def _between(col, start: dt.date, end: dt.date):
    return (col >= dt.datetime.combine(start, dt.time.min)) & (col < dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min))


def dashboard(db: Session, business: Business) -> dict:
    today = business_today(business)
    month_start = today.replace(day=1)
    bid = business.id
    sales = db.scalars(select(Sale).where(Sale.business_id == bid, Sale.status != "cancelled")).all()
    sums = [accounts.summarize(s, today) for s in sales]
    by_status = {}
    for s in sums:
        by_status[s.status_label] = by_status.get(s.status_label, 0) + 1
    collected_month = sum((Decimal(p.amount) for p in db.scalars(select(Payment).where(
        Payment.business_id == bid, Payment.status.in_(("matched", "allocated")),
        _between(Payment.trans_time, month_start, today)))), Decimal(0))
    due_month = Decimal(0)
    for s in sums:
        for st in s.instalments:
            if month_start <= st.installment.due_date <= today:
                due_month += Decimal(st.installment.amount)
    return {
        "today": today,
        "accounts": len(sales),
        "by_status": by_status,
        "contract_value": sum((s.total_due for s in sums), Decimal(0)),
        "total_collected": sum((s.total_paid for s in sums), Decimal(0)),
        "outstanding": sum((s.balance for s in sums), Decimal(0)),
        "arrears": sum((s.arrears for s in sums), Decimal(0)),
        "accounts_in_arrears": sum(1 for s in sums if s.arrears > 0),
        "collected_month": collected_month,
        "due_month": due_month,
        "top_arrears": sorted([s for s in sums if s.arrears > 0], key=lambda s: -s.arrears)[:10],
    }


def commitment_history(db: Session, customer: Customer) -> dict:
    rows = db.scalars(select(Commitment).where(Commitment.customer_id == customer.id)
                      .order_by(Commitment.due_date.desc())).all()
    kept = sum(1 for c in rows if c.status == "fulfilled")
    missed = sum(1 for c in rows if c.status == "missed")
    return {"rows": rows, "kept": kept, "missed": missed, "pending": sum(1 for c in rows if c.status == "pending")}


def pilot_metrics(db: Session, business: Business, start: dt.date, end: dt.date) -> dict:
    """Before/after comparison figures for a period."""
    bid = business.id
    rem = db.scalars(select(Reminder).where(Reminder.business_id == bid, Reminder.scheduled_for >= start,
                                            Reminder.scheduled_for <= end)).all()
    actionable = [r for r in rem if r.status in ("sent", "scheduled") or
                  (r.status == "skipped" and r.skip_reason in ("quiet hours", "daily message limit reached",
                                                               "weekly message limit reached", "stale"))]
    on_time = [r for r in rem if r.status == "sent" and r.sent_at and r.sent_at.date() <= r.scheduled_for + dt.timedelta(days=1)]
    commits = db.scalars(select(Commitment).where(Commitment.business_id == bid, Commitment.due_date >= start,
                                                  Commitment.due_date <= end)).all()
    decided = [c for c in commits if c.status in ("fulfilled", "missed")]
    pays = db.scalars(select(Payment).where(Payment.business_id == bid, _between(Payment.trans_time, start, end))).all()
    collected = sum((Decimal(p.amount) for p in pays if p.status in ("matched", "allocated")), Decimal(0))
    auto = [p for p in pays if p.source in ("mpesa", "mpesa_stk") and p.status == "matched"]
    mpesa = [p for p in pays if p.source in ("mpesa", "mpesa_stk")]
    sales = db.scalars(select(Sale).where(Sale.business_id == bid, Sale.status != "cancelled")).all()
    due = Decimal(0)
    for s in sales:
        for i in s.installments:
            if start <= i.due_date <= end:
                due += Decimal(i.amount)
    msgs = db.scalars(select(Message).where(Message.business_id == bid, Message.direction == "out",
                                            _between(Message.at, start, end))).all()
    cost = sum((whatsapp.message_cost(business, m) for m in msgs), Decimal(0))
    manual = [m for m in msgs if m.sent_by is not None]
    props = db.scalars(select(AIProposal).where(AIProposal.business_id == bid, AIProposal.status != "pending",
                                                _between(AIProposal.created_at, start, end))).all()

    def pct(a, b):
        return round(100 * a / b, 1) if b else None
    return {
        "start": start, "end": end,
        "on_time_followup_pct": pct(len(on_time), len(actionable)),
        "reminders_due": len(actionable), "reminders_on_time": len(on_time),
        "commitments_total": len(commits), "commitments_fulfilled": sum(c.status == "fulfilled" for c in commits),
        "commitments_missed": sum(c.status == "missed" for c in commits),
        "commitment_fulfilment_pct": pct(sum(c.status == "fulfilled" for c in decided), len(decided)),
        "collected": collected, "due": due, "collection_rate_pct": pct(collected, due),
        "auto_matched_pct": pct(len(auto), len(mpesa)), "mpesa_payments": len(mpesa),
        "messages_sent": len(msgs), "messaging_cost": cost,
        "cost_per_shilling": (cost / collected).quantize(Decimal("0.0001")) if collected else None,
        "manual_messages": len(manual),
        "ai_decisions": len(props), "ai_agreed_pct": pct(sum(p.status == "confirmed" for p in props), len(props)),
    }


# =================================================================== advanced reporting

def _month_starts(today: dt.date, n: int) -> list[dt.date]:
    from dateutil.relativedelta import relativedelta
    first = today.replace(day=1)
    return [first - relativedelta(months=i) for i in range(n - 1, -1, -1)]


def monthly_collections(db: Session, business: Business, months: int = 12) -> list[dict]:
    from dateutil.relativedelta import relativedelta
    today = business_today(business)
    starts = _month_starts(today, months)
    sales = db.scalars(select(Sale).where(Sale.business_id == business.id, Sale.status != "cancelled")).all()
    rows = []
    for st in starts:
        end = st + relativedelta(months=1) - dt.timedelta(days=1)
        due = sum((Decimal(i.amount) for s in sales for i in s.installments if st <= i.due_date <= end), Decimal(0))
        collected = sum((Decimal(p.amount) for p in db.scalars(select(Payment).where(
            Payment.business_id == business.id, Payment.status.in_(("matched", "allocated")),
            _between(Payment.trans_time, st, end)))), Decimal(0))
        rows.append({"month": st, "label": st.strftime("%b %y"), "due": due, "collected": collected,
                     "rate": round(float(100 * collected / due), 1) if due else None})
    return rows


AGING_BUCKETS = [("1-30 days", 1, 30), ("31-60 days", 31, 60), ("61-90 days", 61, 90), ("Over 90 days", 91, 10 ** 6)]


def aging(db: Session, business: Business) -> dict:
    today = business_today(business)
    buckets = {b[0]: {"label": b[0], "accounts": 0, "arrears": Decimal(0)} for b in AGING_BUCKETS}
    by_project: dict[str, dict] = {}
    detail = []
    for s in db.scalars(select(Sale).where(Sale.business_id == business.id, Sale.status == "active")):
        summ = accounts.summarize(s, today)
        if summ.arrears <= 0:
            continue
        label = next(b[0] for b in AGING_BUCKETS if b[1] <= max(summ.days_overdue, 1) <= b[2])
        buckets[label]["accounts"] += 1
        buckets[label]["arrears"] += summ.arrears
        proj = s.plot.project.name
        row = by_project.setdefault(proj, {"project": proj, **{b[0]: Decimal(0) for b in AGING_BUCKETS},
                                           "total": Decimal(0)})
        row[label] += summ.arrears
        row["total"] += summ.arrears
        detail.append({"customer": s.customer.name, "ref": s.account_ref, "item": s.plot.label,
                       "arrears": summ.arrears, "days": summ.days_overdue, "bucket": label,
                       "disputed": s.disputed, "sale_id": s.id})
    detail.sort(key=lambda r: -r["days"])
    return {"buckets": list(buckets.values()), "projects": sorted(by_project.values(), key=lambda r: -r["total"]),
            "detail": detail, "labels": [b[0] for b in AGING_BUCKETS]}


def project_performance(db: Session, business: Business) -> list[dict]:
    from ..models import Project
    today = business_today(business)
    out = []
    for p in db.scalars(select(Project).where(Project.business_id == business.id).order_by(Project.name)):
        sales = [s for s in db.scalars(select(Sale).where(Sale.business_id == business.id, Sale.status != "cancelled"))
                 if s.plot.project_id == p.id]
        sums = [accounts.summarize(s, today) for s in sales]
        out.append({"project": p.name, "items": len(p.plots),
                    "available": sum(1 for x in p.plots if x.status == "available"),
                    "reserved": sum(1 for x in p.plots if x.status == "reserved"),
                    "sold": sum(1 for x in p.plots if x.status == "sold"),
                    "contract_value": sum((s.total_due for s in sums), Decimal(0)),
                    "collected": sum((s.total_paid for s in sums), Decimal(0)),
                    "outstanding": sum((s.balance for s in sums), Decimal(0)),
                    "arrears": sum((s.arrears for s in sums), Decimal(0)),
                    "in_arrears": sum(1 for s in sums if s.arrears > 0)})
    return out


def team_activity(db: Session, business: Business, start: dt.date, end: dt.date) -> list[dict]:
    import statistics
    from ..models import User
    out = []
    for u in db.scalars(select(User).where(User.business_id == business.id).order_by(User.name)):
        props = db.scalars(select(AIProposal).where(AIProposal.business_id == business.id, AIProposal.decided_by == u.id,
                                                    _between(AIProposal.decided_at, start, end))).all()
        waits = [(p.decided_at - p.message.at).total_seconds() / 3600 for p in props if p.decided_at and p.message]
        corrected = sum(1 for p in props if p.status in ("corrected", "dismissed"))
        msgs = db.scalar(select(func.count(Message.id)).where(Message.sent_by == u.id, _between(Message.at, start, end))) or 0
        allocated = db.scalar(select(func.count(Payment.id)).where(Payment.allocated_by == u.id, Payment.status == "allocated",
                                                                    _between(Payment.trans_time, start, end))) or 0
        out.append({"user": u.name, "role": u.role, "decisions": len(props), "corrected": corrected,
                    "median_hours": round(statistics.median(waits), 1) if waits else None,
                    "messages": msgs, "allocations": allocated})
    return out


def messaging_monthly(db: Session, business: Business, months: int = 6) -> list[dict]:
    from dateutil.relativedelta import relativedelta
    today = business_today(business)
    out = []
    for st in _month_starts(today, months):
        end = st + relativedelta(months=1) - dt.timedelta(days=1)
        msgs = db.scalars(select(Message).where(Message.business_id == business.id, Message.direction == "out",
                                                _between(Message.at, st, end))).all()
        collected = sum((Decimal(p.amount) for p in db.scalars(select(Payment).where(
            Payment.business_id == business.id, Payment.status.in_(("matched", "allocated")),
            _between(Payment.trans_time, st, end)))), Decimal(0))
        cost = sum((whatsapp.message_cost(business, m) for m in msgs), Decimal(0))
        ok = [m for m in msgs if m.status in ("sent", "delivered", "read", "simulated")]
        out.append({"label": st.strftime("%b %y"), "whatsapp": sum(1 for m in ok if m.channel == "whatsapp"),
                    "sms": sum(1 for m in ok if m.channel == "sms"),
                    "marketing": sum(1 for m in ok if m.pricing_category == "marketing"),
                    "failed": sum(1 for m in msgs if m.status == "failed"), "cost": cost, "collected": collected,
                    "cost_per_kes": (cost / collected).quantize(Decimal("0.0001")) if collected else None})
    return out
