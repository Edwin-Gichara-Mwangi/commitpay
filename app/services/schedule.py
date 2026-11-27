"""Instalment schedule generation.

Deposit (the plan's minimum deposit) is due on the sale's start date. The balance is split
into ``months`` equal monthly instalments, the first one month after the start date. Rounding
differences go on the last instalment so the schedule always sums exactly to the price.
"""
import datetime as dt
from decimal import Decimal, ROUND_DOWN

from dateutil.relativedelta import relativedelta


def build_schedule(price: Decimal, deposit: Decimal, months: int, start: dt.date) -> list[dict]:
    price, deposit = Decimal(price), Decimal(deposit)
    if price <= 0:
        raise ValueError("price must be positive")
    if deposit < 0 or deposit > price:
        raise ValueError("deposit must be between 0 and the price")
    if months < 0:
        raise ValueError("months cannot be negative")
    if months == 0:
        return [{"seq": 0, "kind": "deposit", "due_date": start, "amount": price}]
    rows = []
    if deposit > 0:
        rows.append({"seq": 0, "kind": "deposit", "due_date": start, "amount": deposit})
    balance = price - deposit
    each = (balance / months).quantize(Decimal("1"), rounding=ROUND_DOWN)
    for i in range(1, months + 1):
        amount = each if i < months else balance - each * (months - 1)
        rows.append({"seq": i, "kind": "instalment", "due_date": start + relativedelta(months=i), "amount": amount})
    return rows


def build_milestones(price: Decimal, milestones: list[dict], start: dt.date) -> list[dict]:
    """Milestone plans (e.g. 60% on order, 40% on delivery). Percentages must add up to 100."""
    price = Decimal(price)
    total_pct = sum(Decimal(str(m["pct"])) for m in milestones)
    if not milestones or total_pct != 100:
        raise ValueError("Milestone percentages must add up to 100")
    rows, used = [], Decimal(0)
    for i, m in enumerate(milestones):
        amt = (price * Decimal(str(m["pct"])) / 100).quantize(Decimal("1"), rounding=ROUND_DOWN)
        if i == len(milestones) - 1:
            amt = price - used
        used += amt
        rows.append({"seq": i, "kind": "milestone", "label": str(m.get("label") or f"Milestone {i + 1}")[:60],
                     "due_date": start + dt.timedelta(days=int(m.get("days", 0))), "amount": amt})
    return rows
