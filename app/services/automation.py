"""Automation engine: plans reminders, sends what is due, checks commitments, follows up prospects.

``tick`` is idempotent and safe to run every minute (the web process runs it on a background thread;
``python -m app.cli tick`` runs it from cron).
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Business, Commitment, Customer, Inquiry, Installment, Message, Payment, Reminder, Sale, now
from . import accounts, audit, whatsapp
from .inbox import business_today
from .notify import notify
from .payments import paid_since

log = logging.getLogger(__name__)
RETRY_REASONS = whatsapp.RETRY_LATER
URGENCY = {"overdue": 0, "due_today": 1, "commitment": 2, "before_due": 3}
STALE_DAYS = 3


def _kind(offset: int) -> str:
    return "before_due" if offset < 0 else "due_today" if offset == 0 else "overdue"


def plan_reminders_for_sale(db: Session, sale: Sale, today: dt.date | None = None):
    business = db.get(Business, sale.business_id)
    today = today or business_today(business)
    for inst in sale.installments:
        for off in sorted(set(int(o) for o in business.reminder_offsets)):
            day = inst.due_date + dt.timedelta(days=off)
            if day < today:
                continue
            db.add(Reminder(business_id=sale.business_id, customer_id=sale.customer_id, sale_id=sale.id,
                            installment_id=inst.id, kind=_kind(off), offset_days=off, scheduled_for=day))


def replan_reminders(db: Session, sale: Sale):
    accounts.cancel_pending_reminders(db, sale, "rescheduled")
    plan_reminders_for_sale(db, sale)


def schedule_commitment_reminder(db: Session, c: Commitment):
    db.add(Reminder(business_id=c.business_id, customer_id=c.customer_id, sale_id=c.sale_id, commitment_id=c.id,
                    kind="commitment", offset_days=0, scheduled_for=c.due_date))


def _params(business: Business, r: Reminder, sale: Sale | None, summary, customer: Customer, c: Commitment | None):
    first = customer.name.split()[0]
    paybill = business.paybill or "-"
    what = sale.plot.label if sale else "your plot"
    ref = sale.account_ref if sale else "-"
    if r.kind == "commitment":
        return "commitment_due", [first, f"{c.amount:,.0f}", what, f"{c.due_date:%d %b %Y}", paybill, ref]
    st = next(s for s in summary.instalments if s.installment.id == r.installment_id)
    if r.kind == "before_due":
        return "payment_reminder_upcoming", [first, f"{st.outstanding:,.0f}", what, f"{st.installment.due_date:%d %b %Y}",
                                             paybill, ref, f"{summary.balance:,.0f}"]
    if r.kind == "due_today":
        return "payment_due_today", [first, f"{st.outstanding:,.0f}", what, paybill, ref]
    return "payment_overdue", [first, what, f"{st.installment.due_date:%d %b %Y}", f"{summary.arrears:,.0f}", paybill, ref]


def _skip(r: Reminder, reason: str):
    r.status, r.skip_reason = "skipped", reason


def send_due_reminders(db: Session, business: Business, at: dt.datetime | None = None) -> dict:
    at = at or now()
    today = business_today(business)
    stats = defaultdict(int)
    due = db.scalars(select(Reminder).where(Reminder.business_id == business.id, Reminder.status == "scheduled",
                                            Reminder.scheduled_for <= today,
                                            Reminder.kind != "inquiry_followup")).all()
    by_customer: dict[int, list[Reminder]] = defaultdict(list)
    for r in due:
        by_customer[r.customer_id].append(r)
    for cid, rows in by_customer.items():
        customer = db.get(Customer, cid)
        candidates = []
        for r in rows:
            sale = db.get(Sale, r.sale_id) if r.sale_id else None
            c = db.get(Commitment, r.commitment_id) if r.commitment_id else None
            if (today - r.scheduled_for).days > STALE_DAYS:
                _skip(r, "stale")
                continue
            if sale and sale.status != "active":
                _skip(r, f"account {sale.status}")
                continue
            if sale and sale.disputed:
                _skip(r, "account disputed")
                continue
            summary = accounts.summarize(sale, today) if sale else None
            if r.installment_id:
                st = next((s for s in summary.instalments if s.installment.id == r.installment_id), None)
                if st is None or st.is_paid:
                    _skip(r, "already paid")
                    continue
            if c and (c.status != "pending" or (c.sale_id is None and paid_since(db, c) >= c.amount)):
                _skip(r, f"commitment {c.status}")
                continue
            candidates.append((URGENCY.get(r.kind, 9), r, sale, summary, c))
        if not candidates:
            continue
        reason = whatsapp.policy_check(db, business, customer, at, template="payment_overdue")
        if reason:
            for _, r, *_ in candidates:
                if not any(reason.startswith(x) for x in RETRY_REASONS):
                    _skip(r, reason)
            stats[f"held: {reason}"] += 1
            continue
        candidates.sort(key=lambda x: (x[0], x[1].scheduled_for))
        _, r, sale, summary, c = candidates[0]
        template, params = _params(business, r, sale, summary, customer, c)
        msg = whatsapp.send_template(db, business, customer, template, params, reminder_id=r.id, enforce_policy=False)
        if msg.status == "failed":
            stats["failed"] += 1
            continue  # stays scheduled; retried next tick
        r.status, r.sent_at = "sent", at
        stats["sent"] += 1
        # Same-day reminders for the same customer are covered by the one just sent
        for _, other, *_ in candidates[1:]:
            if other.scheduled_for == r.scheduled_for and other.kind != "commitment":
                _skip(other, "covered by another reminder sent today")
    return dict(stats)


def check_commitments(db: Session, business: Business) -> dict:
    today = business_today(business)
    stats = defaultdict(int)
    grace = dt.timedelta(days=business.commitment_grace_days)
    for c in db.scalars(select(Commitment).where(Commitment.business_id == business.id,
                                                 Commitment.status == "pending")).all():
        got = paid_since(db, c)
        if got >= accounts.q(c.amount):
            c.status, c.checked_at = "fulfilled", now()
            stats["fulfilled"] += 1
            audit.log(db, business.id, "commitment.fulfilled", "commitment", c.id, {"paid": got}, actor="scheduler")
        elif today > c.due_date + grace:
            c.status, c.checked_at = "missed", now()
            stats["missed"] += 1
            audit.log(db, business.id, "commitment.missed", "commitment", c.id, {"paid": got}, actor="scheduler")
            notify(db, business.id, "commitment_missed",
                   f"{c.customer.name} missed a {'tentative ' if c.tentative else ''}commitment of KES {c.amount:,.0f} "
                   f"due {c.due_date:%d %b} (received KES {max(got, 0):,.0f}).",
                   priority=3 if c.tentative else 2, link=f"/customers/{c.customer_id}")
    return dict(stats)


def inquiry_followups(db: Session, business: Business, at: dt.datetime | None = None) -> dict:
    at = at or now()
    stats = defaultdict(int)
    rows = db.scalars(select(Inquiry).where(Inquiry.business_id == business.id, Inquiry.status == "open",
                                            Inquiry.stage.in_(("new", "site_visit", "quoted")),
                                            Inquiry.next_followup_at.is_not(None),
                                            Inquiry.next_followup_at <= at)).all()
    for inq in rows:
        customer = inq.customer
        if customer.is_client and not inq.is_existing_client:
            continue
        if inq.followup_attempts >= business.max_followups_per_inquiry:
            inq.next_followup_at = None
            notify(db, business.id, "followup_cap", f"Follow-up limit reached for prospect {customer.name}. "
                   "Decide whether to call or close the inquiry.", priority=3, link=f"/inquiries/{inq.id}")
            stats["capped"] += 1
            continue
        reason = whatsapp.policy_check(db, business, customer, at, template="inquiry_followup")
        if reason:
            stats[f"held: {reason}"] += 1
            if reason in ("no consent recorded", "automated messaging halted (stop request)", "customer deleted",
                          "no phone number"):
                inq.next_followup_at = None
            continue
        what = inq.project.name if inq.project else "our projects"
        msg = whatsapp.send_template(db, business, customer, "inquiry_followup", [customer.name.split()[0], what],
                                     enforce_policy=False)
        if msg.status == "failed":
            stats["failed"] += 1
            continue
        inq.followup_attempts += 1
        inq.next_followup_at = at + dt.timedelta(days=business.followup_interval_days)
        stats["sent"] += 1
    return dict(stats)


def send_receipts(db: Session, business: Business, at: dt.datetime | None = None) -> dict:
    """WhatsApp/SMS receipt for each newly posted payment (queued here so payment callbacks answer fast)."""
    stats = defaultdict(int)
    if not business.send_receipts:
        return {}
    at = at or now()
    rows = db.scalars(select(Payment).where(Payment.business_id == business.id, Payment.receipt_status.is_(None),
                                            Payment.status.in_(("matched", "allocated")))).all()
    for p in rows:
        if p.created_at < at - dt.timedelta(days=2):
            p.receipt_status = "skipped"  # too old to be useful
            continue
        customer = p.sale.customer
        reason = whatsapp.policy_check(db, business, customer, at, template="payment_received")
        if reason in whatsapp.RETRY_LATER:
            stats["held"] += 1
            continue
        if reason:
            p.receipt_status = "skipped"
            stats["skipped"] += 1
            continue
        s = accounts.summarize(p.sale)
        msg = whatsapp.send_template(db, business, customer, "payment_received",
                                     [customer.name.split()[0], f"{p.amount:,.0f}", p.sale.plot.label, p.trans_id,
                                      f"{s.total_paid:,.0f}", f"{s.balance:,.0f}"], enforce_policy=False)
        p.receipt_status = "sent" if msg.status != "failed" else "failed"
        stats[p.receipt_status] += 1
    return dict(stats)


def retry_failed_with_sms(db: Session, business: Business, at: dt.datetime | None = None) -> dict:
    """WhatsApp messages that failed after sending (delivery status 'failed') get one SMS attempt."""
    at = at or now()
    if not business.sms_fallback_enabled:
        return {}
    n = 0
    for m in db.scalars(select(Message).where(Message.business_id == business.id, Message.direction == "out",
                                              Message.channel == "whatsapp", Message.status == "failed",
                                              Message.template.is_not(None),
                                              Message.at >= at - dt.timedelta(hours=24))).all():
        if whatsapp.is_policy_block(m) or (m.customer and m.customer.automation_halted
                                           and m.template not in whatsapp.ESSENTIAL_TEMPLATES):
            continue
        if whatsapp.in_quiet_hours(business, m.customer, at):
            continue
        if whatsapp.sms_fallback(db, business, m) is not None:
            n += 1
    return {"sms_fallbacks": n} if n else {}


def stk_on_commitments(db: Session, business: Business) -> dict:
    """Optional: on the day a customer promised to pay, send an M-Pesa prompt for that amount."""
    if not business.stk_on_commitment_due or not business.paybill:
        return {}
    from .stk import is_mpesa_number, request_payment
    from ..models import PaymentRequest
    today = business_today(business)
    n = 0
    for c in db.scalars(select(Commitment).where(Commitment.business_id == business.id, Commitment.status == "pending",
                                                 Commitment.due_date == today, Commitment.sale_id.is_not(None))):
        cust = c.customer
        if db.scalar(select(PaymentRequest.id).where(PaymentRequest.commitment_id == c.id)):
            continue
        if not cust.can_message or not is_mpesa_number(cust.phone) or whatsapp.in_quiet_hours(business, cust):
            continue
        owed = accounts.q(c.amount) - max(accounts.q(0), paid_since(db, c))
        if owed <= 0:
            continue
        try:
            request_payment(db, business, c.sale, owed.to_integral_value(), cust.phone, source="commitment",
                            commitment_id=c.id)
            n += 1
        except ValueError:
            continue
    return {"prompts": n} if n else {}


def tick(db: Session, at: dt.datetime | None = None) -> dict:
    from .billing import run_billing
    from .stk import expire_stale
    out = {"_platform": {**run_billing(db), "stk_expired": expire_stale(db)}}
    db.commit()
    for business in db.scalars(select(Business)).all():
        try:
            out[business.slug] = {
                "commitments": check_commitments(db, business),
                "reminders": send_due_reminders(db, business, at),
                "followups": inquiry_followups(db, business, at),
                "receipts": send_receipts(db, business, at),
                "sms_fallback": retry_failed_with_sms(db, business, at),
                "stk": stk_on_commitments(db, business),
            }
            db.commit()
        except Exception:  # keep one tenant's failure from stopping the others
            db.rollback()
            log.exception("automation tick failed for %s", business.slug)
    return out
