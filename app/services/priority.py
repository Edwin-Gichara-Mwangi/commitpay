"""The single prioritised list staff work from each morning."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AIProposal, Business, Commitment, Complaint, HardshipCase, Inquiry, OptOutReview, Payment, Sale
from . import accounts
from .inbox import business_today


def daily_list(db: Session, business: Business) -> dict:
    today = business_today(business)
    bid = business.id
    ready = db.scalars(select(Inquiry).where(Inquiry.business_id == bid, Inquiry.status == "open",
                                             Inquiry.stage == "ready_to_pay").order_by(Inquiry.updated_at)).all()
    due_today = db.scalars(select(Commitment).where(Commitment.business_id == bid, Commitment.status == "pending",
                                                    Commitment.due_date == today)).all()
    missed = db.scalars(select(Commitment).where(Commitment.business_id == bid, Commitment.status == "missed")
                        .order_by(Commitment.due_date)).all()
    replies = db.scalars(select(AIProposal).where(AIProposal.business_id == bid, AIProposal.status == "pending")
                         .order_by(AIProposal.created_at)).all()
    unmatched = db.scalars(select(Payment).where(Payment.business_id == bid, Payment.status == "unmatched")
                           .order_by(Payment.trans_time)).all()
    overdue = []
    for s in db.scalars(select(Sale).where(Sale.business_id == bid, Sale.status == "active")).all():
        summ = accounts.summarize(s, today)
        if summ.arrears > 0:
            overdue.append(summ)
    overdue.sort(key=lambda x: (-x.days_overdue, -x.arrears))
    # Replies needing a decision first (stop / high stakes), then the rest
    replies.sort(key=lambda p: (p.category not in ("stop_request", "payment_commitment"), p.created_at))
    hardship = db.scalars(select(HardshipCase).where(HardshipCase.business_id == bid, HardshipCase.status.in_(
        ("open", "evidence_requested", "evidence_received"))).order_by(HardshipCase.created_at)).all()
    complaints = db.scalars(select(Complaint).where(Complaint.business_id == bid, Complaint.status != "resolved")
                            .order_by(Complaint.created_at)).all()
    optouts = db.scalars(select(OptOutReview).where(OptOutReview.business_id == bid, OptOutReview.status == "pending")
                         .order_by(OptOutReview.created_at)).all()
    auto = db.scalars(select(AIProposal).where(AIProposal.business_id == bid, AIProposal.status == "auto_applied")
                      .order_by(AIProposal.created_at)).all()
    missed.sort(key=lambda c: c.tentative)  # firm promises first
    sections = [
        ("Hardship claims", "hardship", hardship, 1),
        ("Prospects ready to pay", "ready", ready, 1),
        ("Replies awaiting confirmation", "replies", replies, 1),
        ("Commitments due today", "due_today", due_today, 2),
        ("Missed commitments", "missed", missed, 2),
        ("Unmatched payments", "unmatched", unmatched, 2),
        ("Open complaints", "complaints", complaints, 2),
        ("Opt-out reviews", "optouts", optouts, 2),
        ("Automatic actions to spot-check", "auto", auto, 3),
        ("Overdue accounts", "overdue", overdue, 3),
    ]
    return {"today": today, "sections": sections, "total": sum(len(x[2]) for x in sections)}
