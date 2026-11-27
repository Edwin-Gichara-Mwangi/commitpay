"""Two-way inbox: inbound replies (WhatsApp and SMS), AI proposals, staff decisions, autonomy and undo."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import security
from ..models import (AIProposal, Business, Commitment, Complaint, Customer, HardshipCase, Inquiry, Message, Payment,
                      Sale, now)
from . import accounts, ai, audit, autonomy, cases
from .customers import mark_ready_to_pay, record_consent
from .notify import notify


def business_today(business: Business) -> dt.date:
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo(business.timezone or "Africa/Nairobi")).date()


def primary_sale(customer: Customer) -> Sale | None:
    """The account a reply most likely refers to: the open sale with the largest arrears, else the newest."""
    open_sales = [s for s in customer.sales if s.status == "active"]
    if not open_sales:
        return None
    return sorted(open_sales, key=lambda s: (accounts.summarize(s).arrears, s.id), reverse=True)[0]


def build_context(customer: Customer, today: dt.date) -> ai.Context:
    sale = primary_sale(customer)
    ctx = ai.Context(today=today, customer_name=customer.name, is_client=customer.is_client)
    if sale:
        s = accounts.summarize(sale, today)
        ctx.balance, ctx.arrears = s.balance, s.arrears
        ctx.project = sale.plot.project.name
        if s.next_due:
            ctx.next_due_amount, ctx.next_due_date = s.next_due.outstanding, s.next_due.installment.due_date
    return ctx


def find_customer(db: Session, business: Business, phone: str) -> Customer | None:
    p = security.normalize_phone(phone)
    return db.scalar(select(Customer).where(Customer.business_id == business.id,
                                            Customer.phone_hash == security.lookup_hash(p),
                                            Customer.deleted.is_(False)))


def receive(db: Session, business: Business, *, phone: str, text: str, external_id: str | None = None,
            profile_name: str | None = None, engine=None, channel: str = "whatsapp",
            rng=None) -> tuple[Message, AIProposal | None]:
    if external_id and (dup := db.scalar(select(Message).where(Message.external_id == external_id))):
        return dup, None
    customer = find_customer(db, business, phone)
    if customer is None:
        # Unknown sender: record as a new prospect. Consent must be confirmed by staff before reminders.
        from .customers import create_customer
        p = security.normalize_phone(phone)
        customer = create_customer(db, business.id, name=profile_name or f"{channel.upper()} {security.mask_phone(p)}",
                                   phone=p)
        db.add(Inquiry(business_id=business.id, customer=customer, source=channel, stage="new"))
        notify(db, business.id, "new_contact", f"New {channel} contact {customer.name}. Review and record consent.",
               priority=2, link=f"/customers/{customer.id}")
    msg = Message(business_id=business.id, customer_id=customer.id, direction="in", channel=channel,
                  body=text, status="received", external_id=external_id)
    db.add(msg)
    customer.last_inbound_at = now()
    customer.last_inbound_channel = channel
    customer.reminders_paused = True  # pause the active sequence while the reply is interpreted
    db.flush()
    proposal = interpret(db, business, msg, engine=engine, rng=rng)
    return msg, proposal


def attach_media(db: Session, business: Business, customer: Customer, data: bytes, filename: str) -> str:
    """A photo/document the customer sent: attach to their open hardship case, if any."""
    case = db.scalar(select(HardshipCase).where(HardshipCase.customer_id == customer.id,
                                                HardshipCase.status.in_(("open", "evidence_requested",
                                                                         "evidence_received"))))
    if not case:
        return "no open hardship case; file not stored"
    try:
        cases.store_evidence(db, case, data, filename, source="whatsapp")
        return "stored as hardship evidence"
    except ValueError as e:
        return str(e)


def interpret(db: Session, business: Business, msg: Message, engine=None, rng=None) -> AIProposal:
    customer = msg.customer
    today = business_today(business)
    ctx = build_context(customer, today)
    engine = engine or ai.get_engine()
    interp = engine.classify(msg.body, ctx)
    actions, notes, conf, issues = ai.validate(interp, ctx)
    if interp.category == "already_paid":
        notes = verify_paid_claim(db, customer, interp) + notes
    prop = AIProposal(business_id=business.id, message_id=msg.id, customer_id=customer.id, engine=interp.engine,
                      category=interp.category, confidence=conf, evidence=interp.evidence, summary=interp.summary,
                      extracted=interp.extracted_json(), proposed_actions=actions, validation_notes=notes)
    db.add(prop)
    db.flush()
    audit.log(db, business.id, "ai.proposal", "ai_proposal", prop.id,
              {"category": prop.category, "confidence": conf, "engine": prop.engine}, actor="ai")

    # Safety actions that do not touch financial records happen immediately:
    if interp.category == "stop_request":
        record_consent(db, customer, "withdrawn", f"{msg.channel} reply: \"{msg.body[:80]}\"")
        customer.messaging_scope = "none"
        cases.maybe_open_optout_review(db, business, customer, msg.body)
        notify(db, business.id, "stop_request",
               f"PRIORITY 1: {customer.name} asked to stop messages. Automated messaging halted. "
               "Staff may still contact a buyer with a balance about the debt through appropriate channels.",
               priority=1, link=f"/inbox/{prop.id}")
    if interp.ready_to_pay and not ctx.is_client and interp.category == "payment_commitment":
        notify(db, business.id, "ready_to_pay",
               f"PRIORITY 1: prospect {customer.name} indicates they are ready to pay: \"{msg.body[:80]}\"",
               priority=1, link=f"/inbox/{prop.id}")
    if interp.category == "hardship":
        notify(db, business.id, "hardship", f"PRIORITY 1: {customer.name} reports hardship: \"{msg.body[:80]}\"",
               priority=1, link=f"/inbox/{prop.id}")

    ok, reason = autonomy.should_auto(db, business, prop, issues, ctx.is_client, **({"rng": rng} if rng else {}))
    prop.auto_reason = reason
    if ok:
        decide(db, prop, None, action="confirm", auto=True)
    return prop


def verify_paid_claim(db: Session, customer: Customer, interp: ai.Interpretation) -> list[str]:
    """'Already paid' claims are checked automatically against recorded M-Pesa payments."""
    notes = []
    sale_ids = [s.id for s in customer.sales]
    recent = db.scalars(select(Payment).where(Payment.sale_id.in_(sale_ids or [0]),
                                              Payment.trans_time >= now() - dt.timedelta(days=30))
                        .order_by(Payment.trans_time.desc())).all()
    if interp.mpesa_code:
        hit = db.scalar(select(Payment).where(Payment.trans_id == interp.mpesa_code.upper()))
        if hit and hit.sale_id in sale_ids:
            notes.append(f"Verified: M-Pesa {hit.trans_id} for KES {hit.amount:,.0f} is recorded on {hit.sale.account_ref}.")
        elif hit and hit.status == "unmatched":
            notes.append(f"M-Pesa {hit.trans_id} (KES {hit.amount:,.0f}) is in the unmatched queue with reference "
                         f"'{hit.bill_ref}'. Allocate it to this customer if correct.")
        elif hit:
            notes.append(f"M-Pesa {hit.trans_id} is recorded but on a different account. Check before replying.")
        else:
            notes.append(f"No payment with code {interp.mpesa_code} has been received yet.")
    if recent:
        p = recent[0]
        notes.append(f"Latest recorded payment: KES {p.amount:,.0f} on {p.trans_time:%d %b %Y} ({p.trans_id}).")
    elif not interp.mpesa_code:
        notes.append("No payment recorded in the last 30 days.")
    if interp.claimed_amount and not any(Decimal(p.amount) == interp.claimed_amount for p in recent):
        unmatched = db.scalars(select(Payment).where(Payment.business_id == customer.business_id,
                                                     Payment.status == "unmatched",
                                                     Payment.amount == interp.claimed_amount)).all()
        if unmatched:
            notes.append(f"{len(unmatched)} unmatched payment(s) of KES {interp.claimed_amount:,.0f} found; check the queue.")
    for s in customer.sales:
        if interp.claims_cleared and s.status in ("active", "cleared", "overpaid"):
            notes.append(f"{s.account_ref}: " + accounts.verify_clearance(s)["message"])
    return notes


# ------------------------------------------------------------------ staff decisions

def _resume_if_clear(db: Session, customer: Customer, except_id: int | None = None):
    still_pending = db.scalar(select(AIProposal.id).where(AIProposal.customer_id == customer.id,
                                                          AIProposal.status == "pending",
                                                          AIProposal.id != (except_id or 0)))
    customer.reminders_paused = bool(still_pending)


def decide(db: Session, prop: AIProposal, user, *, action: str, category: str | None = None,
           commitments: list[dict] | None = None, note: str | None = None, auto: bool = False) -> list[str]:
    """action: 'confirm' (apply as proposed), 'correct' (apply staff's category/values) or 'dismiss'.
    ``user`` is None only when autonomy applies a proposal (``auto=True``)."""
    if prop.status != "pending":
        raise ValueError("This proposal has already been decided")
    if user is None and not auto:
        raise ValueError("A staff member must decide")
    customer = prop.customer
    business = db.get(Business, prop.business_id)
    results: list[str] = []
    final = category if action == "correct" and category else prop.category
    if final not in ai.CATEGORIES:
        raise ValueError("Unknown category")

    # A stop request that staff correct to something else restores messaging.
    if prop.category == "stop_request" and final != "stop_request" and customer.automation_halted:
        record_consent(db, customer, "restored", "staff corrected a misread stop request", user=user)
        customer.messaging_scope = "all"
        results.append("Automated messaging restored.")

    if action != "dismiss":
        actions = prop.proposed_actions if action == "confirm" else _actions_for(final, commitments, customer)
        results += _apply(db, business, prop, customer, actions, user)
    if auto:
        prop.status = "auto_applied"
    else:
        prop.status = {"confirm": "confirmed", "correct": "corrected", "dismiss": "dismissed"}[action]
        prop.final_category = final if action != "dismiss" else (category or prop.category)
        prop.decided_by = user.id
    prop.decided_at = now()
    prop.message.handled = True
    audit.log(db, prop.business_id, f"ai.{prop.status}", "ai_proposal", prop.id,
              {"ai_category": prop.category, "final_category": prop.final_category, "note": note,
               "auto_reason": prop.auto_reason if auto else None},
              user=user, actor="autonomy" if auto else None)
    _resume_if_clear(db, customer, prop.id)
    return results


def review_auto(db: Session, prop: AIProposal, user, *, correct: bool) -> list[str]:
    """Spot-check of an automatic action. Wrong ones are undone and go back to the queue as pending."""
    if prop.status != "auto_applied":
        raise ValueError("Not an automatically applied proposal")
    if correct:
        prop.status, prop.final_category = "auto_confirmed", prop.category
        prop.decided_by, prop.decided_at = user.id, now()
        audit.log(db, prop.business_id, "ai.auto_confirmed", "ai_proposal", prop.id, user=user)
        return ["Automatic action confirmed."]
    out = undo(db, prop, user)
    prop.status, prop.auto_reverted = "pending", True
    prop.message.handled = False
    prop.customer.reminders_paused = True
    audit.log(db, prop.business_id, "ai.auto_reverted", "ai_proposal", prop.id, {"undone": prop.applied}, user=user)
    prop.applied = []
    return out + ["Back in the queue for a staff decision."]


def undo(db: Session, prop: AIProposal, user) -> list[str]:
    out = []
    customer = prop.customer
    for item in prop.applied or []:
        kind, oid = item.get("kind"), item.get("id")
        if kind == "commitment" and (c := db.get(Commitment, oid)) and c.status == "pending":
            c.status = "cancelled"
            out.append(f"Commitment of KES {c.amount:,.0f} cancelled.")
        elif kind == "inquiry_closed" and (i := db.get(Inquiry, oid)) and i.status == "closed":
            i.status, i.stage, i.closed_reason = "open", item.get("prev_stage", "new"), None
            out.append("Inquiry reopened.")
        elif kind == "halted":
            record_consent(db, customer, "restored", "automatic stop confirmation undone by staff", user=user)
            customer.messaging_scope = "all"
            out.append("Automated messaging restored.")
    return out


def _actions_for(category: str, commitments: list[dict] | None, customer: Customer) -> list[dict]:
    if category in ("payment_commitment", "tentative_commitment"):
        rows = [c for c in (commitments or []) if c.get("amount") or c.get("date")]
        tent = category == "tentative_commitment"
        return [{"type": "create_commitment", **c, "tentative": tent} for c in rows] or [{"type": "staff_review"}]
    if category == "withdrawal_of_interest":
        return [{"type": "escalate_withdrawal"}] if customer.is_client else [{"type": "close_inquiry"}]
    return {"already_paid": [{"type": "verify_payment"}],
            "extension_request": [{"type": "escalate_extension", "requested_date": None}],
            "hardship": [{"type": "open_hardship_case"}, {"type": "request_evidence"}],
            "dispute": [{"type": "flag_dispute"}],
            "complaint": [{"type": "open_complaint"}],
            "stop_request": [{"type": "halt_messaging"}],
            "unclear": [{"type": "staff_review"}]}[category]


def _apply(db: Session, business: Business, prop: AIProposal, customer: Customer, actions: list[dict], user) -> list[str]:
    out = []
    applied = list(prop.applied or [])
    sale = primary_sale(customer)
    group_offset = Decimal(0)
    uid = getattr(user, "id", None)
    actor = None if user else "autonomy"
    case = None
    for a in actions:
        t = a["type"]
        if t == "create_commitment":
            if not a.get("amount") or not a.get("date"):
                out.append("Skipped a commitment without amount or date.")
                continue
            amount = accounts.q(a["amount"])
            due = dt.date.fromisoformat(a["date"]) if isinstance(a["date"], str) else a["date"]
            baseline = (accounts.total_paid(sale) if sale else Decimal(0)) + group_offset
            group_offset += amount
            inquiry = None if sale else db.scalar(select(Inquiry).where(Inquiry.customer_id == customer.id,
                                                                         Inquiry.status == "open"))
            c = Commitment(business_id=business.id, customer_id=customer.id, sale_id=sale.id if sale else None,
                           inquiry_id=inquiry.id if inquiry else None, amount=amount, due_date=due,
                           baseline_paid=baseline, source_message_id=prop.message_id, note=a.get("text"),
                           tentative=bool(a.get("tentative")), created_by=uid)
            db.add(c)
            db.flush()
            from .automation import schedule_commitment_reminder
            schedule_commitment_reminder(db, c)
            applied.append({"kind": "commitment", "id": c.id})
            audit.log(db, business.id, "commitment.create", "commitment", c.id,
                      {"amount": amount, "due": due, "tentative": c.tentative}, user=user, actor=actor)
            out.append(f"{'Tentative c' if c.tentative else 'C'}ommitment recorded: KES {amount:,.0f} by "
                       f"{due:%a %d %b %Y}; checked automatically after that date.")
        elif t == "mark_ready_to_pay":
            inq = db.scalar(select(Inquiry).where(Inquiry.customer_id == customer.id, Inquiry.status == "open"))
            if inq and inq.stage != "ready_to_pay":
                mark_ready_to_pay(db, inq, user=user, reason="from customer reply")
                out.append("Inquiry marked ready to pay (Priority 1).")
        elif t == "verify_payment":
            out.append("Payment claim reviewed against M-Pesa records.")
        elif t == "verify_clearance":
            for s in customer.sales:
                if s.status != "cancelled":
                    r = accounts.verify_clearance(s)
                    accounts.refresh_status(db, s, actor=getattr(user, "email", "autonomy"))
                    out.append(f"{s.account_ref}: {r['message']}")
        elif t == "escalate_extension":
            notify(db, business.id, "extension_request",
                   f"{customer.name} requests an extension" + (f" to {a['requested_date']}" if a.get("requested_date") else "")
                   + ". An authorised person must decide.", priority=2, link=f"/customers/{customer.id}")
            out.append("Extension request sent to the administrator for a decision.")
        elif t == "open_hardship_case":
            case = cases.open_case(db, business, customer, sale=sale, summary=prop.message.body[:500],
                                   proposal_id=prop.id, user=user)
            applied.append({"kind": "hardship_case", "id": case.id})
            out.append("Hardship case opened (Priority 1); reminders on hold until an administrator decides.")
        elif t == "request_evidence":
            case = case or db.scalar(select(HardshipCase).where(HardshipCase.customer_id == customer.id,
                                                                HardshipCase.status.in_(("open", "evidence_requested"))))
            if case:
                msg, link = cases.request_evidence(db, business, case, user=user)
                out.append("Secure upload link sent to the customer." if msg and msg.status != "failed"
                           else f"Could not message the customer; share this upload link another way: {link}")
        elif t == "open_complaint":
            comp = cases.open_complaint(db, business, customer, prop.message.body[:500], sale=sale,
                                        proposal_id=prop.id, user=user)
            applied.append({"kind": "complaint", "id": comp.id})
            out.append("Complaint logged for follow-up.")
        elif t == "close_inquiry":
            for inq in db.scalars(select(Inquiry).where(Inquiry.customer_id == customer.id, Inquiry.status == "open")):
                applied.append({"kind": "inquiry_closed", "id": inq.id, "prev_stage": inq.stage})
                inq.status, inq.stage, inq.closed_reason, inq.next_followup_at = "closed", "lost", "withdrew interest", None
                audit.log(db, business.id, "inquiry.withdrawn", "inquiry", inq.id, user=user, actor=actor)
                out.append("Inquiry closed (no longer interested); follow-ups stopped.")
        elif t == "escalate_withdrawal":
            notify(db, business.id, "withdrawal", f"Buyer {customer.name} wants to withdraw from the purchase. "
                   "Decide on cancellation or refund.", priority=1, link=f"/customers/{customer.id}")
            out.append("Withdrawal request sent to the administrator (cancellation/refund is a staff decision).")
        elif t == "flag_dispute":
            if sale:
                sale.disputed = True
                audit.log(db, business.id, "sale.disputed", "sale", sale.id, {"proposal": prop.id}, user=user, actor=actor)
            notify(db, business.id, "dispute", f"Dispute from {customer.name}: \"{prop.message.body[:80]}\"",
                   priority=2, link=f"/customers/{customer.id}")
            out.append("Account flagged as disputed; reminders paused until resolved.")
        elif t == "halt_messaging":
            if not customer.automation_halted:
                record_consent(db, customer, "withdrawn", "stop request confirmed", user=user)
            applied.append({"kind": "halted"})
            out.append("Automated messaging remains halted for this customer.")
        elif t == "staff_review":
            out.append("Marked as handled by staff.")
    prop.applied = applied
    return out
