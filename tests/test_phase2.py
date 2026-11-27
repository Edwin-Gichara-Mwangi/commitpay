"""Phase 2: new AI categories, autonomy, hardship evidence, complaints, SMS fallback, opt-out review."""
import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app import models as m
from app.config import settings
from app.services import automation, autonomy, cases, inbox, payments, whatsapp
from app.services.ai import Context, RuleEngine

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
R = RuleEngine()


@pytest.fixture(autouse=True)
def evidence_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "evidence_dir", str(tmp_path / "ev"))


def receive(db, biz, text, phone="0712345678", **kw):
    return inbox.receive(db, biz["b"], phone=phone, text=text, engine=R, **kw)


# ---------------------------------------------------------------- categories

@pytest.mark.parametrize("msg,client,cat", [
    ("I lost my job last month, please bear with me", True, "hardship"),
    ("My mother passed away, I will pay after the funeral", True, "hardship"),
    ("Your staff are rude and nobody answers my calls", True, "complaint"),
    ("The amount on my statement is wrong", True, "dispute"),
    ("I'm no longer interested, I found another plot", False, "withdrawal_of_interest"),
    ("I want to cancel my purchase", True, "withdrawal_of_interest"),
    ("I'll try to send 20k on Friday", True, "tentative_commitment"),
    ("Hopefully I can pay by end month", True, "tentative_commitment"),
    ("I will send 20k on Friday", True, "payment_commitment"),
    ("Give me until the 15th", True, "extension_request"),
])
def test_phase2_categories(msg, client, cat):
    assert R.classify(msg, Context(today=dt.date(2026, 11, 27), is_client=client)).category == cat


# ---------------------------------------------------------------- hardship

def test_hardship_flow_with_encrypted_evidence(db, biz, make_sale):
    sale, _ = make_sale()
    c = sale.customer
    _, prop = receive(db, biz, "I was admitted in hospital and can't pay this month")
    assert prop.category == "hardship"
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "hardship")).priority == 1
    out = inbox.decide(db, prop, biz["u"], action="confirm")
    case = db.scalar(select(m.HardshipCase))
    assert case and case.status == "evidence_requested" and c.hardship_hold
    assert any("upload link sent" in o for o in out)
    link_msg = db.scalar(select(m.Message).where(m.Message.template == "hardship_evidence_request"))
    assert case.upload_token in link_msg.body
    # reminders are held
    assert whatsapp.policy_check(db, biz["b"], c, template="payment_overdue") == "on hold: hardship case open"
    # customer uploads through the link
    assert cases.case_for_token(db, case.upload_token) is case
    ev = cases.store_evidence(db, case, PNG, "../../etc/passwd.png", source="customer_link")
    assert ev.filename == ".._.._etc_passwd.png" and ev.content_type == "image/png"
    assert Path(ev.path).read_bytes() != PNG  # encrypted at rest
    assert cases.read_evidence(ev) == PNG
    with pytest.raises(ValueError):
        cases.store_evidence(db, case, b"MZ\x90\x00 not allowed", "virus.exe", source="customer_link")
    # admin approves with an arrangement
    res = cases.decide_case(db, case, biz["u"], "approved", "verified hospital letter", "10k monthly",
                            [{"amount": "10000", "date": (dt.date.today() + dt.timedelta(days=30)).isoformat()}])
    assert not c.hardship_hold and case.upload_token is None
    assert cases.case_for_token(db, "x" * 40) is None
    assert db.scalar(select(m.Commitment).where(m.Commitment.note.contains("hardship"))).amount == Decimal("10000")
    assert "Reminders resume" in res[0]


def test_evidence_link_expires(db, biz, make_sale):
    sale, _ = make_sale()
    case = cases.open_case(db, biz["b"], sale.customer, summary="x")
    cases.evidence_link(biz["b"], case)
    case.token_expires = m.now() - dt.timedelta(minutes=1)
    assert cases.case_for_token(db, case.upload_token) is None


# ---------------------------------------------------------------- complaints & withdrawal

def test_complaint_logged_and_needs_resolution(db, biz, make_sale):
    make_sale()
    _, prop = receive(db, biz, "Very poor service, nobody answers the phone")
    inbox.decide(db, prop, biz["u"], action="confirm")
    comp = db.scalar(select(m.Complaint))
    assert comp and comp.status == "open"
    with pytest.raises(ValueError):
        cases.update_complaint(db, comp, biz["u"], status="resolved", assigned_to=None, resolution="")
    cases.update_complaint(db, comp, biz["u"], status="resolved", assigned_to=biz["u"].id, resolution="called back")
    assert comp.resolved_at


def test_prospect_withdrawal_closes_inquiry_but_buyer_is_escalated(db, biz, make_sale):
    from app.services import customers
    inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={"name": "Ann", "phone": "0722000333", "consent": True})
    _, prop = receive(db, biz, "Sorry, I'm no longer interested", phone="0722000333")
    inbox.decide(db, prop, biz["u"], action="confirm")
    assert inq.status == "closed" and inq.closed_reason == "withdrew interest"
    sale, inq2 = make_sale()
    payments.record_payment(db, biz["b"], trans_id="T1", amount=4900, bill_ref=sale.account_ref)
    _, prop = receive(db, biz, "I want to cancel my purchase")
    assert {"type": "escalate_withdrawal"} in prop.proposed_actions
    inbox.decide(db, prop, biz["u"], action="confirm")
    assert sale.status == "active"  # nothing financial changed
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "withdrawal")).priority == 1


def test_tentative_commitment_miss_is_low_priority(db, biz, make_sale):
    sale, _ = make_sale()
    _, prop = receive(db, biz, "I'll try to send 3,000 tomorrow")
    assert prop.category == "tentative_commitment"
    inbox.decide(db, prop, biz["u"], action="confirm")
    c = db.scalar(select(m.Commitment))
    assert c.tentative
    c.due_date = dt.date.today() - dt.timedelta(days=5)
    automation.check_commitments(db, biz["b"])
    assert c.status == "missed"
    assert db.scalar(select(m.Notification).where(m.Notification.kind == "commitment_missed")).priority == 3


# ---------------------------------------------------------------- autonomy

def _history(db, biz, customer, category, n, agree=True):
    for i in range(n):
        msg = m.Message(business_id=biz["b"].id, customer_id=customer.id, direction="in", body=f"h{i}")
        db.add(msg)
        db.flush()
        db.add(m.AIProposal(business_id=biz["b"].id, message_id=msg.id, customer_id=customer.id, engine="rules",
                            category=category, confidence=0.9, status="confirmed" if agree else "corrected",
                            final_category=category if agree else "unclear"))
    db.flush()


def test_autonomy_only_when_enabled_and_measured(db, biz, make_sale):
    sale, _ = make_sale(plot=biz["plot2"])
    text_ = "I will send 20,000 on Friday"
    _, p1 = receive(db, biz, text_)
    assert p1.status == "pending" and "off" in p1.auto_reason
    rule = autonomy.get_rule(db, biz["b"].id, "payment_commitment")
    rule.enabled, rule.min_samples, rule.holdout_pct = True, 10, 0.0
    _, p2 = receive(db, biz, text_)
    assert p2.status == "pending" and "measured" in p2.auto_reason
    _history(db, biz, sale.customer, "payment_commitment", 12)
    inbox.decide(db, p1, biz["u"], action="confirm")
    inbox.decide(db, p2, biz["u"], action="confirm")
    _, p3 = receive(db, biz, text_)
    assert p3.status == "auto_applied", p3.auto_reason
    created = [a for a in p3.applied if a["kind"] == "commitment"]
    assert created and not sale.customer.reminders_paused
    # hold-out sample still goes to staff
    _, p4 = receive(db, biz, text_, rng=lambda: 0.0)
    rule.holdout_pct = 0.5
    _, p5 = receive(db, biz, text_, rng=lambda: 0.1)
    assert p5.status == "pending" and "sampled" in p5.auto_reason
    # staff spot-check says wrong: undone and back to queue
    out = inbox.review_auto(db, p3, biz["u"], correct=False)
    assert db.get(m.Commitment, created[0]["id"]).status == "cancelled"
    assert p3.status == "pending" and p3.auto_reverted and any("cancelled" in o for o in out)
    assert autonomy.measure(db, biz["b"].id, "payment_commitment", "rules")["n"] >= 15


def test_autonomy_never_for_high_judgement_categories_or_issues(db, biz, make_sale):
    sale, _ = make_sale()
    for cat in ("hardship", "payment_commitment"):
        r = autonomy.get_rule(db, biz["b"].id, cat)
        r.enabled, r.min_samples, r.holdout_pct = True, 10, 0.0
        _history(db, biz, sale.customer, cat, 12)
    _, p = receive(db, biz, "I lost my job")
    assert p.status == "pending" and "always needs" in p.auto_reason
    _, p = receive(db, biz, "I will pay on Friday")  # no amount stated -> an issue
    assert p.status == "pending" and "issue" in p.auto_reason


# ---------------------------------------------------------------- SMS

def test_sms_preference_and_whatsapp_fallback(db, biz, make_sale, monkeypatch):
    sale, _ = make_sale()
    c = sale.customer
    c.preferred_channel = "sms"
    msg = whatsapp.send_template(db, biz["b"], c, "account_statement", list("abcdefg"), enforce_policy=False)
    assert msg.channel == "sms" and msg.status == "simulated"
    c.preferred_channel = "whatsapp"
    monkeypatch.setattr(whatsapp, "_post", lambda b, p: ("failed", None, "131026 receiver incapable"))
    msg = whatsapp.send_template(db, biz["b"], c, "account_statement", list("abcdefg"), enforce_policy=False)
    assert msg.channel == "sms" and msg.fallback_of_id
    # no fallback when blocked by policy
    c.automation_halted = True
    msg = whatsapp.send_template(db, biz["b"], c, "payment_due_today", list("abcde"))
    assert msg.channel == "whatsapp" and msg.status == "failed" and whatsapp.is_policy_block(msg)


def test_inbound_sms_and_reply_by_sms(db, biz, make_sale):
    sale, _ = make_sale()
    msg, prop = receive(db, biz, "I will send 2,000 tomorrow", channel="sms")
    assert msg.channel == "sms" and prop.category == "payment_commitment"
    reply = whatsapp.send_text(db, biz["b"], sale.customer, "Thank you, noted.")
    assert reply.channel == "sms"


# ---------------------------------------------------------------- receipts & opt-out review

def test_receipts_sent_once(db, biz, make_sale):
    sale, _ = make_sale()
    p, _ = payments.record_payment(db, biz["b"], trans_id="T1", amount=4900, bill_ref=sale.account_ref)
    automation.send_receipts(db, biz["b"])
    automation.send_receipts(db, biz["b"])
    rec = db.scalars(select(m.Message).where(m.Message.template == "payment_received")).all()
    assert len(rec) == 1 and p.receipt_status == "sent" and "4,900" in rec[0].body


def test_optout_review_workflow(db, biz, make_sale):
    biz["b"].optout_review_enabled = True
    sale, _ = make_sale()
    c = sale.customer
    receive(db, biz, "Stop messaging me")
    r = db.scalar(select(m.OptOutReview))
    assert r and r.status == "pending" and c.automation_halted
    with pytest.raises(ValueError):
        cases.decide_optout(db, r, biz["u"], "essential_only", "")
    cases.decide_optout(db, r, biz["u"], "essential_only", "Contractual necessity to confirm payments, per legal advice.")
    assert whatsapp.policy_check(db, biz["b"], c, template="payment_received") is None
    assert whatsapp.policy_check(db, biz["b"], c, template="payment_overdue") == "automated messaging halted (stop request)"
    biz["b"].optout_review_enabled = False  # switching the workflow off blocks everything again
    assert whatsapp.policy_check(db, biz["b"], c, template="payment_received") is not None


def test_no_review_when_workflow_off(db, biz, make_sale):
    make_sale()
    receive(db, biz, "STOP")
    assert db.scalar(select(m.OptOutReview)) is None


# ---------------------------------------------------------------- migration

def test_migration_adds_missing_columns(db):
    from app.migrate import upgrade
    eng = db.get_bind()
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE payments DROP COLUMN receipt_status"))
        conn.execute(text("ALTER TABLE customers DROP COLUMN hardship_hold"))
    added = upgrade(eng)
    assert set(added) == {"payments.receipt_status", "customers.hardship_hold"}
    assert upgrade(eng) == []
