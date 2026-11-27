"""Later phases: M-Pesa prompts & payment links, billing, industries & milestone plans, advanced reports."""
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import models as m
from app.services import accounts, automation, billing, payments, reports, stk, whatsapp
from app.services.industries import apply_presets, term
from app.services.schedule import build_milestones

D = Decimal


def ok_callback(pr, receipt="QSTK123ABC", amount=None):
    return {"Body": {"stkCallback": {"CheckoutRequestID": pr.checkout_request_id, "ResultCode": 0, "ResultDesc": "ok",
            "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": float(amount or pr.amount)},
                                          {"Name": "MpesaReceiptNumber", "Value": receipt},
                                          {"Name": "PhoneNumber", "Value": 254712345678}]}}}}


# ---------------------------------------------------------------- industries & milestones

def test_milestones_sum_and_labels():
    rows = build_milestones(D("99999"), [{"label": "Deposit", "pct": 60, "days": 0},
                                         {"label": "On delivery", "pct": 40, "days": 30}], dt.date(2026, 1, 1))
    assert sum(r["amount"] for r in rows) == D("99999") and rows[1]["label"] == "On delivery"
    assert rows[1]["due_date"] == dt.date(2026, 1, 31)
    with pytest.raises(ValueError):
        build_milestones(D(100), [{"label": "a", "pct": 50, "days": 0}], dt.date(2026, 1, 1))


def test_furniture_business_uses_its_own_words_and_plans(db, biz, make_sale):
    from app.services import customers
    biz["b"].industry = "furniture"
    n = apply_presets(db, biz["project"])
    assert n == 3 and term(biz["b"], "item") == "Order"
    assert biz["plot"].label.endswith("Order 12")
    plan = next(p for p in biz["project"].plans if p.name.startswith("60%"))
    inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Ann", "phone": "0722000333", "consent": True})
    sale = accounts.create_sale(db, business_id=biz["b"].id, customer=inq.customer, plot=biz["plot"], plan=plan,
                                start_date=dt.date.today(), inquiry=inq)
    assert [i.amount for i in sale.installments] == [D("14940"), D("9960")]
    assert sale.min_deposit == D("14940") and sale.installments[0].label == "Deposit on order"


def test_deposit_percentage_plan(db, biz):
    plan = m.PaymentPlan(business_id=biz["b"].id, project_id=biz["project"].id, name="pct", months=12,
                         min_deposit=D(0), min_deposit_pct=D(20))
    assert plan.min_deposit_for(D(200000)) == D(40000)


# ---------------------------------------------------------------- M-Pesa prompts

def test_stk_request_and_callback_posts_once(db, biz, make_sale):
    sale, inq = make_sale()
    with pytest.raises(ValueError, match="Safaricom"):
        stk.request_payment(db, biz["b"], sale, 1000, "+447700900123")
    with pytest.raises(ValueError):
        stk.request_payment(db, biz["b"], sale, 300000, "0712345678")
    pr = stk.request_payment(db, biz["b"], sale, 4900, "0712345678")
    assert pr.status == "pending" and pr.checkout_request_id.startswith("SIM-")
    bad = ok_callback(pr)
    bad["Body"]["stkCallback"]["CheckoutRequestID"] = "other"
    assert stk.handle_callback(db, pr.callback_token, bad)["ResultCode"] == 1
    assert stk.handle_callback(db, pr.callback_token, ok_callback(pr))["ResultCode"] == 0
    stk.handle_callback(db, pr.callback_token, ok_callback(pr))  # retry
    # Safaricom may also send the C2B confirmation for the same receipt
    payments.record_payment(db, biz["b"], trans_id="QSTK123ABC", amount=4900, bill_ref=sale.account_ref)
    db.refresh(sale)
    assert pr.status == "paid" and accounts.total_paid(sale) == D("4900")
    assert sale.payments[0].source == "mpesa_stk" and inq.status == "closed"


def test_stk_cancelled(db, biz, make_sale):
    sale, _ = make_sale()
    pr = stk.request_payment(db, biz["b"], sale, 100, "0712345678")
    stk.handle_callback(db, pr.callback_token, {"Body": {"stkCallback": {
        "CheckoutRequestID": pr.checkout_request_id, "ResultCode": 1032, "ResultDesc": "Request cancelled by user"}}})
    assert pr.status == "cancelled" and accounts.total_paid(sale) == 0


def test_payment_link_rate_limit(db, biz, make_sale):
    sale, _ = make_sale()
    link = stk.get_or_create_link(db, sale)
    assert stk.link_for_token(db, link.token) is link and stk.get_or_create_link(db, sale) is link
    for _ in range(3):
        stk.request_payment(db, biz["b"], sale, 100, "0712345678", source="link", link=link)
    with pytest.raises(ValueError, match="already waiting"):
        stk.request_payment(db, biz["b"], sale, 100, "0712345678", source="link", link=link)
    link.expires_at = m.now() - dt.timedelta(seconds=1)
    assert stk.link_for_token(db, link.token) is None


def test_prompt_on_commitment_day(db, biz, make_sale):
    sale, _ = make_sale()
    biz["b"].stk_on_commitment_due = True
    c = m.Commitment(business_id=biz["b"].id, customer_id=sale.customer_id, sale_id=sale.id, amount=D(2000),
                     due_date=automation.business_today(biz["b"]), baseline_paid=D(0))
    db.add(c)
    db.flush()
    assert automation.stk_on_commitments(db, biz["b"]) == {"prompts": 1}
    assert automation.stk_on_commitments(db, biz["b"]) == {}  # once only
    assert db.scalar(select(m.PaymentRequest)).commitment_id == c.id


# ---------------------------------------------------------------- billing

def test_trial_then_plan_invoice_and_suspension(db, biz, make_sale):
    b = biz["b"]
    sale, _ = make_sale()
    billing.start_trial(b)
    assert billing.standing(db, b) == "trial"
    b.trial_ends_at = m.now() - dt.timedelta(seconds=1)
    assert billing.standing(db, b) == "trial_ended"
    assert "trial ended" in whatsapp.policy_check(db, b, sale.customer, template="payment_overdue")
    assert billing.messaging_block(db, b, "payment_received") is None  # receipts always go out
    billing.choose_plan(db, b, "starter", biz["u"])
    assert billing.standing(db, b) == "active"
    b.period_start = m.now() - dt.timedelta(days=31)
    for i in range(510):
        db.add(m.Message(business_id=b.id, customer_id=sale.customer_id, direction="out", body="x", status="delivered",
                         at=m.now() - dt.timedelta(days=1)))
    db.flush()
    inv = billing.close_period(db, b, end=m.now())
    assert inv.messages_used == 510 and inv.overage_fee == D("15.00") and inv.total == D("3015.00")
    inv.due_date = (m.now() - dt.timedelta(days=billing.GRACE_DAYS + 1)).date()
    assert billing.standing(db, b) == "suspended"
    assert "overdue" in whatsapp.policy_check(db, b, sale.customer, template="payment_overdue")
    biz["u"].phone = "0712345678"
    pr = stk.request_invoice_payment(db, inv, "0712345678", biz["u"])
    stk.handle_callback(db, pr.callback_token, ok_callback(pr, receipt="QSUB0001XY"))
    assert inv.status == "paid" and billing.standing(db, b) == "active"


def test_run_billing_rolls_period(db, biz):
    b = biz["b"]
    billing.choose_plan(db, b, "growth", biz["u"])
    b.period_end = m.now() - dt.timedelta(minutes=1)
    assert billing.run_billing(db)["invoiced"] == 1
    assert b.period_end > m.now() and db.scalar(select(m.Invoice)).total == D("7500")


# ---------------------------------------------------------------- reports

def test_aging_and_collections(db, biz, make_sale):
    sale, _ = make_sale(start=dt.date.today() - dt.timedelta(days=70))
    payments.record_payment(db, biz["b"], trans_id="T1", amount=4900, bill_ref=sale.account_ref,
                            trans_time=m.now() - dt.timedelta(days=60))
    a = reports.aging(db, biz["b"])
    assert sum(x["accounts"] for x in a["buckets"]) == 1 and a["detail"][0]["arrears"] > 0
    rows = reports.monthly_collections(db, biz["b"])
    assert len(rows) == 12 and sum(r["collected"] for r in rows) == D(4900)
    assert reports.project_performance(db, biz["b"])[0]["collected"] == D(4900)


def test_autonomy_follows_plan(db, biz, make_sale):
    from app.services import autonomy, inbox
    from app.services.ai import RuleEngine
    sale, _ = make_sale()
    billing.choose_plan(db, biz["b"], "starter", biz["u"])
    r = autonomy.get_rule(db, biz["b"].id, "payment_commitment")
    r.enabled = True
    _, p = inbox.receive(db, biz["b"], phone="0712345678", text="I will send 2,000 tomorrow", engine=RuleEngine())
    assert p.status == "pending" and "not included" in p.auto_reason
