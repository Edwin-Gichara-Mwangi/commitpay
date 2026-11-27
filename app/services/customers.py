"""Customer capture, existing-client detection and inquiry conversion."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import security
from ..models import ConsentRecord, Customer, Inquiry, Sale, now
from . import audit
from .notify import notify

CONSENT_WORDING = ("I agree to receive messages about my inquiry, purchase and payments on WhatsApp "
                   "and SMS. I can reply STOP at any time.")


def find_matches(db: Session, business_id: int, *, phone=None, email=None, national_id=None, name=None) -> list[dict]:
    """Return existing customers that look like the person being entered (strong = same phone/email/ID)."""
    conds, strong_hashes = [], {}
    p = security.normalize_phone(phone)
    e = security.normalize_email(email)
    nid = (national_id or "").strip().upper() or None
    if p:
        strong_hashes["phone"] = security.lookup_hash(p)
        conds.append(Customer.phone_hash == strong_hashes["phone"])
    if e:
        strong_hashes["email"] = security.lookup_hash(e)
        conds.append(Customer.email_hash == strong_hashes["email"])
    if nid:
        strong_hashes["national_id"] = security.lookup_hash(nid)
        conds.append(Customer.national_id_hash == strong_hashes["national_id"])
    n = security.normalize_name(name)
    if n and len(n) >= 5:
        conds.append(Customer.name_norm == n)
    if not conds:
        return []
    rows = db.scalars(select(Customer).where(Customer.business_id == business_id, Customer.deleted.is_(False),
                                             or_(*conds))).all()
    out = []
    for c in rows:
        on = [k for k, h in strong_hashes.items() if getattr(c, f"{k}_hash") == h]
        if n and c.name_norm == n:
            on.append("name")
        out.append({"customer": c, "matched_on": on, "strong": any(k != "name" for k in on),
                    "is_client": c.is_client})
    out.sort(key=lambda m: (not m["strong"], not m["is_client"]))
    return out


def record_consent(db: Session, customer: Customer, action: str, source: str, user=None, wording=CONSENT_WORDING):
    db.add(ConsentRecord(business_id=customer.business_id, customer_id=customer.id, action=action,
                         source=source, wording=wording, recorded_by=getattr(user, "id", None)))
    if action in ("given", "restored"):
        customer.consent_given = True
        customer.consent_at = now()
        customer.consent_source = source
        if action == "restored":
            customer.automation_halted = False
            customer.halted_reason = None
    elif action == "withdrawn":
        customer.automation_halted = True
        customer.halted_reason = source
    audit.log(db, customer.business_id, f"consent.{action}", "customer", customer.id, {"source": source}, user=user)


def create_customer(db: Session, business_id: int, *, name, phone=None, email=None, national_id=None,
                    country=None, timezone="Africa/Nairobi", consent=False, consent_source=None, user=None) -> Customer:
    c = Customer(business_id=business_id, name=name.strip(), name_norm=security.normalize_name(name),
                 country=country or None, timezone=timezone or "Africa/Nairobi")
    c.phone = phone
    c.email = email
    c.national_id = national_id
    db.add(c)
    db.flush()
    audit.log(db, business_id, "customer.create", "customer", c.id, {"name": c.name}, user=user)
    if consent:
        record_consent(db, c, "given", consent_source or "captured by staff", user=user)
    return c


def open_inquiry(db: Session, business_id: int, *, customer_data: dict, project_id=None, plot_id=None,
                 plan_id=None, source=None, stage="new", notes=None, use_customer_id=None, user=None,
                 followup_days: int = 1) -> tuple[Inquiry, dict]:
    """Create an inquiry. If the details belong to an existing customer we reuse that record; if that
    customer is already a client the inquiry goes into the existing-clients sub-section and the admin is alerted."""
    info = {"reused": False, "existing_client": False, "matches": []}
    customer = None
    if use_customer_id:
        customer = db.get(Customer, int(use_customer_id))
        if not customer or customer.business_id != business_id:
            raise ValueError("Customer not found")
    else:
        matches = [m for m in find_matches(db, business_id, phone=customer_data.get("phone"),
                                           email=customer_data.get("email"),
                                           national_id=customer_data.get("national_id")) if m["strong"]]
        info["matches"] = matches
        if matches:
            customer = matches[0]["customer"]
    if customer:
        info["reused"] = True
        if customer_data.get("consent") and not customer.consent_given:
            record_consent(db, customer, "given", customer_data.get("consent_source") or "captured by staff", user)
    else:
        customer = create_customer(db, business_id, user=user, **customer_data)

    inq = Inquiry(business_id=business_id, customer=customer, project_id=project_id or None, plot_id=plot_id or None,
                  plan_id=plan_id or None, source=source, stage=stage, notes=notes,
                  next_followup_at=now() + dt.timedelta(days=followup_days))
    db.add(inq)
    if customer.is_client:
        inq.is_existing_client = True
        info["existing_client"] = True
    db.flush()
    audit.log(db, business_id, "inquiry.create", "inquiry", inq.id,
              {"customer_id": customer.id, "existing_client": inq.is_existing_client, "reused": info["reused"]},
              user=user)
    if inq.is_existing_client:
        notify(db, business_id, "existing_client_inquiry",
               f"Existing client {customer.name} has inquired about another plot. Recorded under their client record.",
               priority=2, link=f"/customers/{customer.id}")
    if stage == "ready_to_pay":
        mark_ready_to_pay(db, inq, user=user, reason="captured as ready to pay")
    return inq, info


def mark_ready_to_pay(db: Session, inq: Inquiry, user=None, reason: str = "staff update"):
    inq.stage = "ready_to_pay"
    notify(db, inq.business_id, "ready_to_pay",
           f"PRIORITY 1: {inq.customer.name} is ready to pay ({reason}). Create the sale and send the account number.",
           priority=1, link=f"/inquiries/{inq.id}")
    audit.log(db, inq.business_id, "inquiry.ready_to_pay", "inquiry", inq.id, {"reason": reason}, user=user)


def handle_first_payment(db: Session, sale: Sale):
    """Conversion: once a payment is recorded the inquiry is closed and linked to the client record,
    so the person is not followed up as both a prospect and a buyer."""
    inquiries = db.scalars(select(Inquiry).where(Inquiry.customer_id == sale.customer_id, Inquiry.status == "open",
                                                 or_(Inquiry.id == sale.inquiry_id,
                                                     Inquiry.converted_sale_id == sale.id,
                                                     Inquiry.plot_id == sale.plot_id))).all()
    for inq in inquiries:
        inq.status = "closed"
        inq.stage = "converted"
        inq.closed_reason = "converted"
        inq.converted_sale_id = sale.id
        inq.next_followup_at = None
        audit.log(db, sale.business_id, "inquiry.converted", "inquiry", inq.id, {"sale_id": sale.id}, actor="system")
    # the "ready to pay" alerts for these inquiries are now dealt with
    from ..models import Notification, Reminder
    links = [f"/inquiries/{i.id}" for i in inquiries]
    for n in db.scalars(select(Notification).where(Notification.kind == "ready_to_pay", Notification.read.is_(False),
                                                   Notification.link.in_(links or ["-"]))):
        n.read = True
    # cancel any outstanding prospect follow-ups for those inquiries
    for r in db.scalars(select(Reminder).where(Reminder.inquiry_id.in_([i.id for i in inquiries] or [0]),
                                               Reminder.status == "scheduled")):
        r.status = "cancelled"
        r.skip_reason = "inquiry converted"
    return inquiries
