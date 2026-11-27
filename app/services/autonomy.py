"""Confidence-based autonomy.

The AI may act without prior confirmation only when *all* of these hold:

1. the category is one where an automatic action is low-risk and reversible (``ELIGIBLE``); extensions,
   hardship, disputes, complaints and unclear messages always go to staff;
2. an administrator has switched autonomy on for that category;
3. the engine's *measured* precision for that category - how often staff agreed when the AI chose it,
   over at least ``min_samples`` decided replies - meets the agreed threshold;
4. the proposal's own confidence meets the threshold and the deterministic checks found no issues;
5. it was not drawn into the hold-out sample, which still goes to staff so the measurement stays current.

Every automatic action is listed for spot-checking and can be undone.
"""
from __future__ import annotations

import datetime as dt
import random

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AIProposal, AutonomyRule, Business, now

ELIGIBLE = {
    "payment_commitment": "Record the commitment(s) and schedule the check",
    "tentative_commitment": "Record the tentative commitment(s)",
    "already_paid": "Mark the claim as checked against M-Pesa records",
    "stop_request": "Confirm the stop (messaging is halted on receipt anyway)",
    "withdrawal_of_interest": "Close a prospect's inquiry (never for buyers)",
}
LABELLED = ("confirmed", "corrected", "dismissed", "auto_confirmed")
WINDOW_DAYS = 180


def get_rule(db: Session, business_id: int, category: str) -> AutonomyRule:
    r = db.scalar(select(AutonomyRule).where(AutonomyRule.business_id == business_id,
                                             AutonomyRule.category == category))
    if r is None:
        r = AutonomyRule(business_id=business_id, category=category)
        db.add(r)
        db.flush()
    return r


def measure(db: Session, business_id: int, category: str, engine: str | None = None,
            days: int = WINDOW_DAYS) -> dict:
    """Agreement between the AI's category and the staff decision, for replies the AI put in ``category``."""
    q = select(AIProposal).where(AIProposal.business_id == business_id, AIProposal.category == category,
                                 AIProposal.created_at >= now() - dt.timedelta(days=days))
    if engine:
        q = q.where(AIProposal.engine == engine)
    rows = [p for p in db.scalars(q) if p.status in LABELLED or p.auto_reverted]
    agreed = sum(1 for p in rows if p.status in ("confirmed", "auto_confirmed") and not p.auto_reverted)
    n = len(rows)
    return {"n": n, "agreed": agreed, "precision": round(agreed / n, 3) if n else None}


def should_auto(db: Session, business: Business, prop: AIProposal, issues: int, is_client: bool,
                rng=random.random) -> tuple[bool, str]:
    cat = prop.category
    if cat not in ELIGIBLE:
        return False, "this category always needs a staff decision"
    if cat == "withdrawal_of_interest" and is_client:
        return False, "withdrawal by a buyer always needs a staff decision"
    from .billing import plan_of
    if not plan_of(business).autonomy:
        return False, f"autonomy is not included in the {plan_of(business).name} plan"
    rule = get_rule(db, business.id, cat)
    if not rule.enabled:
        return False, "autonomy is off for this category"
    if issues:
        return False, f"the system's checks found {issues} issue(s)"
    if prop.confidence < rule.min_confidence:
        return False, f"confidence {prop.confidence:.0%} below {rule.min_confidence:.0%}"
    m = measure(db, business.id, cat, prop.engine)
    if m["n"] < rule.min_samples:
        return False, f"only {m['n']} staff-decided replies measured (need {rule.min_samples})"
    if m["precision"] < rule.min_precision:
        return False, f"measured precision {m['precision']:.0%} below {rule.min_precision:.0%}"
    if rng() < rule.holdout_pct:
        return False, "sampled for staff review to keep the accuracy measurement current"
    return True, (f"applied automatically: measured precision {m['precision']:.0%} over {m['n']} decisions, "
                  f"confidence {prop.confidence:.0%}")


def overview(db: Session, business: Business, engine: str) -> list[dict]:
    out = []
    for cat, what in ELIGIBLE.items():
        rule = get_rule(db, business.id, cat)
        m = measure(db, business.id, cat, engine)
        ready = (m["n"] >= rule.min_samples and m["precision"] is not None and m["precision"] >= rule.min_precision)
        out.append({"category": cat, "what": what, "rule": rule, "m": m, "meets": ready})
    return out
