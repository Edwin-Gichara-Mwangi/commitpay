"""Functional tests for the core scenarios in the project abstract."""
import datetime as dt
from decimal import Decimal

from sqlalchemy import select

from app import models as m
from app.services import accounts, automation, customers, inbox, mpesa, payments, priority
from app.services.ai import Context, RuleEngine, validate
from app.services.schedule import build_schedule

D = Decimal


def c2b(ref, amount, trans="QK1", shortcode="600999"):
    return {"TransactionType": "Pay Bill", "TransID": trans, "TransTime": "20261120103000", "TransAmount": str(amount),
            "BusinessShortCode": shortcode, "BillRefNumber": ref, "MSISDN": "2547 ***** 678", "FirstName": "JANE"}


# ---------------------------------------------------------------- instalment schedule

def test_schedule_sums_to_price_and_is_monthly():
    rows = build_schedule(D("200000"), D("50000"), 36, dt.date(2026, 1, 31))
    assert len(rows) == 37
    assert sum(r["amount"] for r in rows) == D("200000")
    assert rows[0]["kind"] == "deposit" and rows[0]["amount"] == D("50000")
    assert rows[1]["due_date"] == dt.date(2026, 2, 28)  # end-of-month clamp
    assert rows[-1]["due_date"] == dt.date(2029, 1, 31)


def test_cash_plan_single_payment():
    rows = build_schedule(D("24900"), D("0"), 0, dt.date(2026, 1, 1))
    assert len(rows) == 1 and rows[0]["amount"] == D("24900")


def test_sale_generates_schedule_ref_and_reminders(db, biz, make_sale):
    sale, _ = make_sale()
    assert len(sale.installments) == 7
    assert sale.account_ref.startswith("KTG12") and len(sale.account_ref) <= 12
    assert db.scalar(select(m.Reminder).where(m.Reminder.sale_id == sale.id)) is not None


# ---------------------------------------------------------------- M-Pesa matching

def test_validation_rejects_unknown_reference(db, biz, make_sale):
    sale, _ = make_sale()
    assert mpesa.validate(db, biz["b"], c2b(sale.account_ref, 1000))["ResultCode"] == "0"
    assert mpesa.validate(db, biz["b"], c2b("NOPE123", 1000))["ResultCode"] == "C2B00012"
    assert mpesa.validate(db, biz["b"], c2b(sale.account_ref, 0))["ResultCode"] == "C2B00013"
    assert mpesa.validate(db, biz["b"], c2b(sale.account_ref, 10, shortcode="111"))["ResultCode"] == "C2B00015"


def test_confirmation_matches_by_reference_and_is_idempotent(db, biz, make_sale):
    sale, _ = make_sale()
    ref = sale.account_ref.lower()[:3] + "-" + sale.account_ref[3:]  # customers mistype case/dashes
    mpesa.confirm(db, biz["b"], c2b(ref, 5000, "QAA1"))
    mpesa.confirm(db, biz["b"], c2b(ref, 5000, "QAA1"))  # Safaricom retry
    assert accounts.total_paid(sale) == D("5000")
    assert len(sale.payments) == 1


def test_unmatched_payment_goes_to_queue_and_can_be_allocated(db, biz, make_sale):
    sale, _ = make_sale()
    mpesa.confirm(db, None, c2b("WRONG", 3000, "QBB2"))  # business resolved from shortcode
    p = db.scalar(select(m.Payment).where(m.Payment.trans_id == "QBB2"))
    assert p.status == "unmatched" and p.sale_id is None
    payments.allocate_unmatched(db, p, sale, biz["u"])
    assert p.status == "allocated" and accounts.total_paid(sale) == D("3000")


# ---------------------------------------------------------------- clearance

def test_cleared_partial_and_overpaid(db, biz, make_sale):
    sale, _ = make_sale()
    payments.record_payment(db, biz["b"], trans_id="T1", amount=15000, bill_ref=sale.account_ref)
    r = accounts.verify_clearance(sale)
    assert r["result"] == "open" and r["balance"] == D("9900")
    assert sale.status == "active"
    payments.record_payment(db, biz["b"], trans_id="T2", amount=9900, bill_ref=sale.account_ref)
    assert accounts.verify_clearance(sale)["result"] == "cleared"
    assert sale.status == "cleared"
    assert not db.scalars(select(m.Reminder).where(m.Reminder.sale_id == sale.id,
                                                   m.Reminder.status == "scheduled")).all()
    payments.record_payment(db, biz["b"], trans_id="T3", amount=100, bill_ref=sale.account_ref)
    assert sale.status == "overpaid"
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "overpaid")).priority == 1


def test_below_minimum_deposit_status(db, biz, make_sale):
    sale, _ = make_sale()
    payments.record_payment(db, biz["b"], trans_id="T1", amount=1000, bill_ref=sale.account_ref)
    assert accounts.summarize(sale).status == "below_min_deposit"
    payments.record_payment(db, biz["b"], trans_id="T2", amount=3900, bill_ref=sale.account_ref)
    assert accounts.summarize(sale).status == "partial"


# ---------------------------------------------------------------- inquiries

def test_priority1_when_prospect_ready_to_pay(db, biz):
    inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Peter", "phone": "0711000111",
                                                                     "consent": True})
    customers.mark_ready_to_pay(db, inq)
    n = db.scalar(select(m.Notification).where(m.Notification.kind == "ready_to_pay"))
    assert n.priority == 1


def test_ai_reply_from_prospect_raises_priority1(db, biz):
    inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Peter", "phone": "0711000111",
                                                                     "consent": True})
    inbox.receive(db, biz["b"], phone="254711000111", text="Yes I'm ready to pay the deposit, send me the paybill",
                  engine=RuleEngine())
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "ready_to_pay")).priority == 1


def test_inquiry_converts_on_first_payment(db, biz, make_sale):
    sale, inq = make_sale()
    assert inq.status == "open" and not sale.customer.is_client
    payments.record_payment(db, biz["b"], trans_id="T1", amount=4900, bill_ref=sale.account_ref)
    assert inq.status == "closed" and inq.stage == "converted" and inq.converted_sale_id == sale.id
    assert sale.customer.is_client


def test_existing_client_detected_and_linked(db, biz, make_sale):
    sale, _ = make_sale(phone="0712345678")
    payments.record_payment(db, biz["b"], trans_id="T1", amount=4900, bill_ref=sale.account_ref)
    n_customers = len(db.scalars(select(m.Customer)).all())
    matches = customers.find_matches(db, biz["b"].id, phone="+254 712 345 678")
    assert matches and matches[0]["is_client"]
    inq, info = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Jane W.", "phone": "254712345678"})
    assert info["existing_client"] and inq.is_existing_client
    assert inq.customer_id == sale.customer_id
    assert len(db.scalars(select(m.Customer)).all()) == n_customers  # no duplicate
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "existing_client_inquiry"))


# ---------------------------------------------------------------- replies

def test_reply_pauses_reminders_and_creates_two_commitments(db, biz, make_sale):
    sale, _ = make_sale(plot=biz["plot2"])  # price 200,000
    customer = sale.customer
    msg, prop = inbox.receive(db, biz["b"], phone="0712345678",
                              text="I will send 50,000 on Friday and clear the rest at the end of next month",
                              engine=RuleEngine())
    assert customer.reminders_paused
    assert prop.category == "payment_commitment"
    amounts = [a["amount"] for a in prop.proposed_actions if a["type"] == "create_commitment"]
    assert amounts == [50000.0, 150000.0]
    # No record changes until staff confirm
    assert not db.scalars(select(m.Commitment)).all()
    inbox.decide(db, prop, biz["u"], action="confirm")
    cs = db.scalars(select(m.Commitment).order_by(m.Commitment.due_date)).all()
    assert [c.amount for c in cs] == [D("50000"), D("150000")]
    assert cs[1].baseline_paid == D("50000")  # second check counts only money beyond the first promise
    assert not customer.reminders_paused


def test_missed_commitment_is_detected(db, biz, make_sale):
    sale, _ = make_sale()
    c = m.Commitment(business_id=biz["b"].id, customer_id=sale.customer_id, sale_id=sale.id, amount=D("5000"),
                     due_date=dt.date.today() - dt.timedelta(days=5), baseline_paid=D("0"))
    db.add(c)
    db.flush()
    automation.check_commitments(db, biz["b"])
    assert c.status == "missed"
    c2 = m.Commitment(business_id=biz["b"].id, customer_id=sale.customer_id, sale_id=sale.id, amount=D("2000"),
                      due_date=dt.date.today() + dt.timedelta(days=3), baseline_paid=D("0"))
    db.add(c2)
    db.flush()
    payments.record_payment(db, biz["b"], trans_id="T9", amount=2000, bill_ref=sale.account_ref)
    assert c2.status == "fulfilled"


def test_already_paid_claim_is_checked_against_mpesa(db, biz, make_sale):
    sale, _ = make_sale()
    payments.record_payment(db, biz["b"], trans_id="QKL3XY12AB", amount=4900, bill_ref=sale.account_ref)
    _, prop = inbox.receive(db, biz["b"], phone="0712345678", text="I already paid, code QKL3XY12AB",
                            engine=RuleEngine())
    assert prop.category == "already_paid"
    assert any("Verified" in n for n in prop.validation_notes)


def test_stop_request_halts_messaging_immediately(db, biz, make_sale):
    sale, _ = make_sale()
    _, prop = inbox.receive(db, biz["b"], phone="0712345678", text="STOP sending me messages", engine=RuleEngine())
    c = sale.customer
    assert prop.category == "stop_request" and c.automation_halted and not c.can_message
    assert db.scalar(select(m.ConsentRecord).where(m.ConsentRecord.action == "withdrawn"))
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "stop_request")).priority == 1
    # Staff correct a misread: messaging restored
    inbox.decide(db, prop, biz["u"], action="correct", category="unclear")
    assert not c.automation_halted


def test_ai_never_changes_records_before_confirmation(db, biz, make_sale):
    sale, _ = make_sale()
    before = (sale.status, sale.disputed, accounts.total_paid(sale))
    _, prop = inbox.receive(db, biz["b"], phone="0712345678", text="This balance is wrong, I dispute it",
                            engine=RuleEngine())
    assert (sale.status, sale.disputed, accounts.total_paid(sale)) == before
    inbox.decide(db, prop, biz["u"], action="confirm")
    assert sale.disputed


# ---------------------------------------------------------------- reminders

def test_reminder_sent_and_policy_respected(db, biz, make_sale):
    sale, _ = make_sale(start=dt.date.today())  # deposit due today -> due_today reminder
    automation.send_due_reminders(db, biz["b"])
    out = db.scalars(select(m.Message).where(m.Message.direction == "out")).all()
    assert len(out) == 1 and out[0].template == "payment_due_today" and sale.account_ref in out[0].body
    # Halted customer gets nothing further
    sale.customer.automation_halted = True
    r = m.Reminder(business_id=biz["b"].id, customer_id=sale.customer_id, sale_id=sale.id,
                   installment_id=sale.installments[0].id, kind="overdue", scheduled_for=dt.date.today())
    db.add(r)
    db.flush()
    automation.send_due_reminders(db, biz["b"])
    assert r.status == "skipped"


def test_no_reminders_without_consent(db, biz, make_sale):
    sale, _ = make_sale(consent=False)
    automation.send_due_reminders(db, biz["b"])
    assert not db.scalars(select(m.Message).where(m.Message.direction == "out", m.Message.status != "failed")).all()


def test_followup_cap_per_inquiry(db, biz):
    biz["b"].max_followups_per_inquiry = 2
    inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Ann", "phone": "0722000333",
                                                                     "consent": True})
    for i in range(4):
        inq.next_followup_at = m.now() - dt.timedelta(minutes=1)
        automation.inquiry_followups(db, biz["b"], at=m.now() + dt.timedelta(days=i * 10))
    assert inq.followup_attempts == 2
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "followup_cap"))


def test_priority_list_sections(db, biz, make_sale):
    sale, _ = make_sale()
    mpesa.confirm(db, biz["b"], c2b("WRONG", 3000, "QZZ"))
    inbox.receive(db, biz["b"], phone="0712345678", text="hello", engine=RuleEngine())
    lst = priority.daily_list(db, biz["b"])
    names = {key: items for _, key, items, _ in lst["sections"]}
    assert len(names["unmatched"]) == 1 and len(names["replies"]) == 1


def test_multi_tenant_isolation(db, biz, make_sale):
    sale, _ = make_sale()
    other = m.Business(name="Other", slug="other", paybill="700000")
    db.add(other)
    db.flush()
    assert mpesa.validate(db, other, c2b(sale.account_ref, 100, shortcode="700000"))["ResultCode"] == "C2B00012"
    assert customers.find_matches(db, other.id, phone="0712345678") == []
