"""Phase 2 case handling: hardship claims (with secure evidence upload), service complaints,
and the formal opt-out review workflow."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import security
from ..config import settings
from ..models import (Business, Complaint, Customer, Evidence, HardshipCase, OptOutReview, Sale, now)
from . import accounts, audit
from .notify import notify


# =================================================================== hardship

def open_case(db: Session, business: Business, customer: Customer, *, sale: Sale | None = None, summary: str = "",
              proposal_id: int | None = None, user=None) -> HardshipCase:
    existing = db.scalar(select(HardshipCase).where(HardshipCase.customer_id == customer.id,
                                                    HardshipCase.status.in_(("open", "evidence_requested",
                                                                             "evidence_received"))))
    if existing:
        if summary:
            existing.summary = ((existing.summary or "") + "\n" + summary).strip()
        return existing
    case = HardshipCase(business_id=business.id, customer=customer, sale=sale, summary=summary,
                        proposal_id=proposal_id)
    db.add(case)
    customer.hardship_hold = True
    db.flush()
    audit.log(db, business.id, "hardship.open", "hardship_case", case.id, {"customer_id": customer.id},
              user=user, actor=None if user else "system")
    notify(db, business.id, "hardship", f"PRIORITY 1: hardship case opened for {customer.name}. "
           "Reminders are on hold until an administrator decides.", priority=1, link=f"/hardship/{case.id}")
    return case


def evidence_link(business: Business, case: HardshipCase) -> str:
    if not case.upload_token or not case.token_expires or case.token_expires < now():
        case.upload_token = security.new_token(32)
        case.token_expires = now() + dt.timedelta(days=business.evidence_link_days)
    return f"{settings.public_base_url.rstrip('/')}/evidence/{case.upload_token}"


def request_evidence(db: Session, business: Business, case: HardshipCase, user=None):
    """Send the customer a private upload link. Returns (message or None, link)."""
    from . import whatsapp
    link = evidence_link(business, case)
    if case.status == "open":
        case.status = "evidence_requested"
    msg = None
    c = case.customer
    if c.consent_given and not c.automation_halted and c.phone:
        msg = whatsapp.send_template(db, business, c, "hardship_evidence_request",
                                     [c.name.split()[0], link, business.evidence_link_days], user=user)
    audit.log(db, business.id, "hardship.evidence_requested", "hardship_case", case.id,
              {"sent": bool(msg and msg.status != "failed")}, user=user, actor=None if user else "system")
    return msg, link


def case_for_token(db: Session, token: str) -> HardshipCase | None:
    if not token or len(token) < 20:
        return None
    case = db.scalar(select(HardshipCase).where(HardshipCase.upload_token == token))
    if not case or not case.is_open or not case.token_expires or case.token_expires < now():
        return None
    return case


MAX_FILES_PER_CASE = 10


def store_evidence(db: Session, case: HardshipCase, data: bytes, filename: str, source: str, user=None) -> Evidence:
    if len(data) > settings.evidence_max_mb * 1024 * 1024:
        raise ValueError(f"File too large (max {settings.evidence_max_mb} MB).")
    ctype = security.sniff_file_type(data)
    if not ctype:
        raise ValueError("Only PDF, JPG and PNG files are accepted.")
    if len(case.evidence) >= MAX_FILES_PER_CASE:
        raise ValueError("The maximum number of files for this case has been reached.")
    folder = Path(settings.evidence_dir) / str(case.business_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.bin"
    path.write_bytes(security.encrypt_bytes(data))
    safe_name = re.sub(r"[^\w.\- ]", "_", (filename or "upload"))[:120] or "upload"
    ev = Evidence(business_id=case.business_id, case=case, filename=safe_name, content_type=ctype, size=len(data),
                  sha256=hashlib.sha256(data).hexdigest(), path=str(path), source=source,
                  uploaded_by=getattr(user, "id", None))
    db.add(ev)
    if case.status in ("open", "evidence_requested"):
        case.status = "evidence_received"
    db.flush()
    audit.log(db, case.business_id, "evidence.upload", "evidence", ev.id,
              {"case": case.id, "size": len(data), "type": ctype, "source": source},
              user=user, actor=None if user else source)
    notify(db, case.business_id, "evidence", f"Hardship evidence received from {case.customer.name}.",
           priority=1, link=f"/hardship/{case.id}")
    return ev


def read_evidence(ev: Evidence) -> bytes:
    if not ev.path:
        raise FileNotFoundError("deleted under the retention policy")
    return security.decrypt_bytes(Path(ev.path).read_bytes())


def decide_case(db: Session, case: HardshipCase, user, decision: str, note: str, arrangement: str = "",
                commitments: list[dict] | None = None) -> list[str]:
    """Administrator decision. 'approved' may record an agreed arrangement as dated commitments."""
    if decision not in ("approved", "declined", "closed"):
        raise ValueError("bad decision")
    if not case.is_open:
        raise ValueError("Case already decided")
    out = []
    case.status, case.decision_note, case.arrangement = decision, note, arrangement or None
    case.decided_by, case.decided_at = user.id, now()
    case.upload_token = None
    customer = case.customer
    if not db.scalar(select(HardshipCase.id).where(HardshipCase.customer_id == customer.id, HardshipCase.id != case.id,
                                                   HardshipCase.status.in_(("open", "evidence_requested",
                                                                            "evidence_received")))):
        customer.hardship_hold = False
    if decision == "approved" and commitments:
        from ..models import Commitment
        from .automation import schedule_commitment_reminder
        offset = Decimal(0)
        for c in commitments:
            if not c.get("amount") or not c.get("date"):
                continue
            amt = accounts.q(c["amount"])
            cm = Commitment(business_id=case.business_id, customer_id=customer.id, sale_id=case.sale_id,
                            amount=amt, due_date=dt.date.fromisoformat(c["date"]),
                            baseline_paid=(accounts.total_paid(case.sale) if case.sale else Decimal(0)) + offset,
                            note=f"hardship arrangement (case {case.id})", created_by=user.id)
            offset += amt
            db.add(cm)
            db.flush()
            schedule_commitment_reminder(db, cm)
            out.append(f"Arrangement: KES {amt:,.0f} by {cm.due_date:%d %b %Y}.")
    audit.log(db, case.business_id, f"hardship.{decision}", "hardship_case", case.id,
              {"note": note, "arrangement": arrangement}, user=user)
    out.insert(0, f"Hardship case {decision}." + ("" if customer.hardship_hold else " Reminders resume."))
    return out


def purge_old_evidence(db: Session) -> int:
    n = 0
    for b in db.scalars(select(Business)):
        cutoff = now() - dt.timedelta(days=b.evidence_retention_days)
        rows = db.scalars(select(Evidence).join(HardshipCase).where(
            Evidence.business_id == b.id, Evidence.path.is_not(None), HardshipCase.decided_at.is_not(None),
            HardshipCase.decided_at < cutoff)).all()
        for ev in rows:
            try:
                Path(ev.path).unlink(missing_ok=True)
            except OSError:
                continue
            ev.path = None
            audit.log(db, b.id, "evidence.purged", "evidence", ev.id, actor="retention")
            n += 1
    return n


# =================================================================== complaints

def open_complaint(db: Session, business: Business, customer: Customer, summary: str, *, sale=None,
                   proposal_id=None, user=None) -> Complaint:
    c = Complaint(business_id=business.id, customer=customer, sale_id=sale.id if sale else None,
                  proposal_id=proposal_id, summary=summary)
    db.add(c)
    db.flush()
    audit.log(db, business.id, "complaint.open", "complaint", c.id, {"customer_id": customer.id}, user=user,
              actor=None if user else "system")
    notify(db, business.id, "complaint", f"Complaint from {customer.name}: \"{summary[:80]}\"", priority=2,
           link=f"/complaints/{c.id}")
    return c


def update_complaint(db: Session, c: Complaint, user, *, status: str, assigned_to: int | None, resolution: str):
    if status not in ("open", "in_progress", "resolved"):
        raise ValueError("bad status")
    before = {"status": c.status, "assigned_to": c.assigned_to}
    c.status, c.assigned_to = status, assigned_to
    if resolution:
        c.resolution = resolution
    if status == "resolved" and not c.resolved_at:
        if not c.resolution:
            raise ValueError("Record how the complaint was resolved.")
        c.resolved_at = now()
    audit.log(db, c.business_id, "complaint.update", "complaint", c.id,
              {"before": before, "status": status, "assigned_to": assigned_to}, user=user)


# =================================================================== opt-out review

def maybe_open_optout_review(db: Session, business: Business, customer: Customer, text: str):
    if not business.optout_review_enabled:
        return None
    if db.scalar(select(OptOutReview.id).where(OptOutReview.customer_id == customer.id,
                                               OptOutReview.status == "pending")):
        return None
    balance = sum((accounts.summarize(s).balance for s in customer.sales if s.status == "active"), Decimal(0))
    r = OptOutReview(business_id=business.id, customer=customer, request_text=text[:500], balance_at_request=balance)
    db.add(r)
    db.flush()
    audit.log(db, business.id, "optout.review_opened", "optout_review", r.id, {"balance": balance}, actor="system")
    return r


def decide_optout(db: Session, r: OptOutReview, user, decision: str, basis: str) -> str:
    """uphold: nothing changes. essential_only: receipts and statements may still be sent (needs a recorded legal
    basis). consent_restored: the customer opted back in (needs evidence). Reminders never resume automatically."""
    from .customers import record_consent
    if r.status != "pending":
        raise ValueError("Already decided")
    if decision not in ("uphold", "essential_only", "consent_restored"):
        raise ValueError("bad decision")
    if decision != "uphold" and len(basis.strip()) < 15:
        raise ValueError("Record the legal basis or the customer's opt-in evidence (at least a sentence).")
    c = r.customer
    if decision == "uphold":
        c.messaging_scope = "none"
        msg = "Opt-out upheld: no automated messages."
    elif decision == "essential_only":
        c.messaging_scope = "essential"
        msg = "Only payment receipts and statements may be sent; no reminders or follow-ups."
    else:
        record_consent(db, c, "restored", f"opt-out review: {basis[:150]}", user=user)
        c.messaging_scope = "all"
        msg = "Consent restored; automated messages resume."
    r.status, r.decision, r.basis, r.decided_by, r.decided_at = "decided", decision, basis, user.id, now()
    audit.log(db, r.business_id, f"optout.{decision}", "optout_review", r.id, {"basis": basis}, user=user)
    return msg
