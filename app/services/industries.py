"""Adapting the system to other instalment businesses: vocabulary and standard payment plans per industry.

The data model is the same everywhere (a *project* groups *items*; a sale of an item follows a payment plan);
only the words on screen and in customer messages, and the usual plan shapes, change.
"""
from __future__ import annotations

from decimal import Decimal

INDUSTRIES: dict[str, dict] = {
    "land": {
        "label": "Land & plot sales", "project": "Project", "projects": "Projects", "item": "Plot", "items": "Plots",
        "item_hint": "e.g. 12 or 1-40", "size_hint": "50x100",
        "presets": [
            {"name": "Cash", "months": 0, "min_deposit_pct": 0},
            {"name": "12 months", "months": 12, "markup_pct": 10, "min_deposit_pct": 15},
            {"name": "24 months", "months": 24, "markup_pct": 20, "min_deposit_pct": 15},
            {"name": "36 months", "months": 36, "markup_pct": 30, "min_deposit_pct": 20},
        ]},
    "furniture": {
        "label": "Custom furniture", "project": "Product range", "projects": "Product ranges", "item": "Order",
        "items": "Orders", "item_hint": "order no., e.g. F-101", "size_hint": "e.g. 3-seater, oak",
        "presets": [
            {"name": "60% deposit, 40% on delivery", "kind": "milestones", "milestones": [
                {"label": "Deposit on order", "pct": 60, "days": 0}, {"label": "On delivery", "pct": 40, "days": 30}]},
            {"name": "50 / 50", "kind": "milestones", "milestones": [
                {"label": "Deposit on order", "pct": 50, "days": 0}, {"label": "On delivery", "pct": 50, "days": 21}]},
            {"name": "3 months", "months": 3, "min_deposit_pct": 40},
        ]},
    "interiors": {
        "label": "Interior fit-out", "project": "Client project", "projects": "Client projects", "item": "Job",
        "items": "Jobs", "item_hint": "job no., e.g. J-07", "size_hint": "e.g. kitchen + wardrobes",
        "presets": [
            {"name": "40 / 30 / 30 milestones", "kind": "milestones", "milestones": [
                {"label": "Mobilisation", "pct": 40, "days": 0}, {"label": "Mid-works", "pct": 30, "days": 30},
                {"label": "Handover", "pct": 30, "days": 60}]},
            {"name": "6 months after handover", "months": 6, "min_deposit_pct": 50},
        ]},
    "solar": {
        "label": "Solar installation", "project": "System package", "projects": "System packages",
        "item": "Installation", "items": "Installations", "item_hint": "serial / site, e.g. S-2041",
        "size_hint": "e.g. 3 kW + 5 kWh battery",
        "presets": [
            {"name": "Cash", "months": 0, "min_deposit_pct": 0},
            {"name": "50% deposit, 50% on commissioning", "kind": "milestones", "milestones": [
                {"label": "Deposit", "pct": 50, "days": 0}, {"label": "On commissioning", "pct": 50, "days": 14}]},
            {"name": "12 months", "months": 12, "markup_pct": 15, "min_deposit_pct": 25},
        ]},
    "other": {
        "label": "Other instalment business", "project": "Project", "projects": "Projects", "item": "Item",
        "items": "Items", "item_hint": "item no.", "size_hint": "description",
        "presets": [{"name": "Cash", "months": 0, "min_deposit_pct": 0},
                    {"name": "6 months", "months": 6, "min_deposit_pct": 20}]},
}


def vocab(business) -> dict:
    return INDUSTRIES.get(getattr(business, "industry", None) or "land", INDUSTRIES["land"])


def term(business, key: str) -> str:
    return vocab(business)[key]


def apply_presets(db, project, user=None) -> int:
    """Create the industry's standard payment plans on a project (skips names that already exist)."""
    from ..models import PaymentPlan
    from . import audit
    have = {p.name for p in project.plans}
    n = 0
    for pr in vocab(project.business)["presets"]:
        if pr["name"] in have:
            continue
        plan = PaymentPlan(business_id=project.business_id, project_id=project.id, name=pr["name"],
                           months=pr.get("months", 0), kind=pr.get("kind", "monthly"), milestones=pr.get("milestones"),
                           markup_pct=Decimal(str(pr.get("markup_pct", 0))), min_deposit=Decimal(0),
                           min_deposit_pct=Decimal(str(pr["min_deposit_pct"])) if "min_deposit_pct" in pr else None)
        db.add(plan)
        n += 1
    db.flush()
    db.expire(project, ["plans"])
    audit.log(db, project.business_id, "plans.presets", "project", project.id, {"added": n}, user=user)
    return n
