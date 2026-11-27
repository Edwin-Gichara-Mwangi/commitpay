"""End-to-end through HTTP: setup, forms with CSRF, roles, M-Pesa and WhatsApp webhooks, statements."""
import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy import create_engine

from app import db as dbmod
from app import models as m
from app.db import Base


@pytest.fixture()
def client(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(dbmod, "SessionLocal", S)
    monkeypatch.setattr(dbmod, "engine", eng)
    from app.main import create_app
    app = create_app()

    def _db():
        s = S()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[dbmod.get_db] = _db
    with TestClient(app) as c:
        c.S = S
        yield c


def tok(c, url):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(url).text).group(1)


def post(c, url, data, page="/"):
    return c.post(url, data={**data, "csrf": tok(c, page)}, follow_redirects=True)


def test_full_flow(client):
    c = client
    assert c.get("/", follow_redirects=True).url.path == "/setup"
    r = post(c, "/setup", {"business_name": "Acme Lands", "paybill": "600111", "name": "Owner",
                           "email": "o@acme.test", "password": "long-password-1"}, "/setup")
    assert r.status_code == 200
    assert c.post("/projects", data={"name": "X", "code": "XX"}).status_code == 400  # CSRF enforced
    post(c, "/projects", {"name": "Kitengela", "code": "KTG", "location": "K"})
    s = c.S()
    proj = s.scalar(select(m.Project))
    post(c, f"/projects/{proj.id}/plots", {"numbers": "1-5", "price": "200000"})
    post(c, f"/projects/{proj.id}/plans", {"name": "12m", "months": "12", "min_deposit": "50000", "markup_pct": "0"})
    r = post(c, "/inquiries", {"name": "Jane Doe", "phone": "0712000111", "consent": "1", "stage": "ready_to_pay",
                               "project_id": str(proj.id)})
    assert "Inquiry" in r.text
    s = c.S()
    inq = s.scalar(select(m.Inquiry))
    assert s.scalar(select(m.Notification).where(m.Notification.priority == 1))
    plot = s.scalars(select(m.Plot)).first()
    plan = s.scalar(select(m.PaymentPlan))
    r = post(c, f"/inquiries/{inq.id}/sale", {"plot_id": plot.id, "plan_id": plan.id,
                                               "start_date": dt.date.today().isoformat()})
    assert "Account number for M-Pesa" in r.text
    s = c.S()
    sale = s.scalar(select(m.Sale))
    biz = s.scalar(select(m.Business))
    base = f"/payments-api/c2b/{biz.callback_token}"
    pay = {"TransID": "QWE123", "TransAmount": "50000", "BusinessShortCode": "600111",
           "BillRefNumber": sale.account_ref, "TransTime": "20261120120000", "MSISDN": "2547 ***** 111"}
    assert c.post(f"{base}/validation", json=pay).json()["ResultCode"] == "0"
    assert c.post(f"{base}/validation", json={**pay, "BillRefNumber": "XXX"}).json()["ResultCode"] == "C2B00012"
    assert c.post("/payments-api/c2b/wrong-token/validation", json=pay).status_code == 404
    assert c.post(f"{base}/confirmation", json=pay).json()["ResultCode"] == "0"
    s = c.S()
    assert s.scalar(select(m.Inquiry)).status == "closed"
    # existing client lookup API
    j = c.get("/api/customers/lookup", params={"phone": "+254712000111"}).json()
    assert j and j[0]["is_client"]
    # WhatsApp inbound webhook
    wa = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "123"},
          "contacts": [{"wa_id": "254712000111", "profile": {"name": "Jane"}}],
          "messages": [{"from": "254712000111", "id": "wamid.1", "type": "text",
                        "text": {"body": "I will pay 20k on Friday"}}]}}]}]}
    s.get(m.Business, biz.id).whatsapp_phone_number_id = "123"
    s.commit()
    assert c.post("/webhooks/whatsapp", json=wa).status_code == 200
    s = c.S()
    prop = s.scalar(select(m.AIProposal))
    assert prop.category == "payment_commitment"
    assert "Review reply" in c.get(f"/inbox/{prop.id}").text
    r = post(c, f"/inbox/{prop.id}/decide", {"action": "confirm"}, f"/inbox/{prop.id}")
    assert "Commitment recorded" in r.text
    # statement PDF
    r = c.get(f"/sales/{sale.id}/statement.pdf")
    assert r.status_code == 200 and r.content[:4] == b"%PDF"
    # webhook verification handshake
    assert c.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "change-me",
                                                "hub.challenge": "42"}).text == "42"
    # viewer cannot change things
    post(c, "/admin/users", {"name": "V", "email": "v@acme.test", "role": "viewer", "password": "viewer-pass-1"},
         "/admin/users")
    post(c, "/logout", {})
    post(c, "/login", {"email": "v@acme.test", "password": "viewer-pass-1", "next": "/"}, "/login")
    r = c.post(f"/sales/{sale.id}/payments", data={"amount": "1", "paid_on": "2026-01-01", "csrf": tok(c, "/")})
    assert r.status_code == 403
    assert c.get("/admin/settings").status_code == 403


def test_phase2_http(client, tmp_path, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "evidence_dir", str(tmp_path))
    c = client
    post(c, "/setup", {"business_name": "Acme", "paybill": "600111", "name": "Owner", "email": "o@acme.test",
                       "password": "long-password-1"}, "/setup")
    r = post(c, "/inquiries", {"name": "Jane Doe", "phone": "0712000111", "consent": "1"})
    s = c.S()
    cust = s.scalar(select(m.Customer))
    biz = s.scalar(select(m.Business))
    # inbound SMS reporting hardship
    r = c.post(f"/webhooks/sms/{biz.callback_token}", data={"from": "+254712000111", "text": "I lost my job",
                                                               "id": "ATX1"})
    assert r.status_code == 200 and r.text == "OK"
    assert c.post("/webhooks/sms/bad-token", data={"from": "1", "text": "x"}).status_code == 404
    s = c.S()
    prop = s.scalar(select(m.AIProposal))
    assert prop.category == "hardship" and prop.message.channel == "sms"
    post(c, f"/inbox/{prop.id}/decide", {"action": "confirm"}, f"/inbox/{prop.id}")
    s = c.S()
    case = s.scalar(select(m.HardshipCase))
    assert case.upload_token
    for url in ("/cases", "/cases?tab=complaints", "/cases?tab=optouts", f"/hardship/{case.id}", "/admin/autonomy",
                "/inbox", f"/conversations/{cust.id}", "/admin/settings"):
        assert c.get(url).status_code == 200, url
    # the customer's upload page works without logging in
    anon = TestClient(c.app)
    page = anon.get(f"/evidence/{case.upload_token}")
    assert page.status_code == 200 and "Hello Jane" in page.text and page.headers["cache-control"] == "no-store"
    t = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = anon.post(f"/evidence/{case.upload_token}", data={"csrf": t},
                  files={"file": ("letter.pdf", b"%PDF-1.4 test", "application/pdf")}, follow_redirects=True)
    assert "received securely" in r.text
    assert anon.get("/evidence/not-a-real-token-at-all-xxxxxxxx").status_code == 200  # friendly "not valid" page
    s = c.S()
    ev = s.scalar(select(m.Evidence))
    assert ev and ev.source == "customer_link"
    assert anon.get(f"/hardship/{case.id}/evidence/{ev.id}", follow_redirects=False).status_code == 303  # login
    r = c.get(f"/hardship/{case.id}/evidence/{ev.id}")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 test"
    # autonomy settings save
    r = post(c, "/admin/autonomy/payment_commitment", {"enabled": "1", "min_confidence": "0.85",
                                                       "min_precision": "0.95", "min_samples": "30",
                                                       "holdout_pct": "0.1"}, "/admin/autonomy")
    assert "ON" in r.text
    assert c.post("/admin/autonomy/hardship", data={"min_confidence": "0.9", "min_precision": "0.9", "min_samples": "30",
                                                    "holdout_pct": "0.1", "csrf": tok(c, "/")}).status_code == 400


def test_later_phases_http(client, monkeypatch):
    from app.config import settings
    c = client
    monkeypatch.setattr(settings, "allow_signup", True)
    assert c.get("/signup").status_code == 200
    r = post(c, "/signup", {"business_name": "Jua Solar", "industry": "solar", "name": "Amina", "email": "a@jua.test",
                            "password": "long-password-1", "phone": "0711222333", "agree": "1"}, "/signup")
    assert "Get set up" in r.text and "System packages" in r.text  # checklist + industry vocabulary
    s = c.S()
    b = s.scalar(select(m.Business))
    assert b.industry == "solar" and b.plan_code == "trial" and b.trial_ends_at
    post(c, "/projects", {"name": "Home 3kW", "code": "H3"})
    s = c.S()
    p = s.scalar(select(m.Project))
    post(c, f"/projects/{p.id}/plots", {"numbers": "1-3", "price": "300000"})
    r = post(c, f"/projects/{p.id}/presets", {})
    assert "standard plan" in r.text and "On commissioning" in r.text
    r = post(c, f"/projects/{p.id}/plans", {"name": "bad", "kind": "milestones", "milestones": "A:50:0"})
    assert "add up to 100" in r.text
    post(c, "/inquiries", {"name": "Otieno", "phone": "0712000999", "consent": "1", "project_id": str(p.id)})
    s = c.S()
    inq = s.scalar(select(m.Inquiry))
    plan = s.scalar(select(m.PaymentPlan).where(m.PaymentPlan.kind == "milestones"))
    plot = s.scalar(select(m.Plot))
    post(c, f"/inquiries/{inq.id}/sale", {"plot_id": plot.id, "plan_id": plan.id, "start_date": dt.date.today().isoformat()})
    s = c.S()
    sale = s.scalar(select(m.Sale))
    page = c.get(f"/sales/{sale.id}").text
    assert "Installation 1" in page and "Send M-Pesa prompt" in page
    r = post(c, f"/sales/{sale.id}/stk", {"amount": "150000", "phone": "0712000999"}, f"/sales/{sale.id}")
    assert "M-Pesa prompt sent" in r.text
    s = c.S()
    pr = s.scalar(select(m.PaymentRequest))
    r = c.post(f"/payments-api/stk/{pr.callback_token}", json={"Body": {"stkCallback": {
        "CheckoutRequestID": pr.checkout_request_id, "ResultCode": 0, "ResultDesc": "ok", "CallbackMetadata": {
            "Item": [{"Name": "Amount", "Value": 150000}, {"Name": "MpesaReceiptNumber", "Value": "QXY12345AB"}]}}}})
    assert r.json()["ResultCode"] == 0
    # payment link page works without login
    r = post(c, f"/sales/{sale.id}/payment-link", {}, f"/sales/{sale.id}")
    s = c.S()
    link = s.scalar(select(m.PaymentLink))
    anon = TestClient(c.app)
    page = anon.get(f"/pay/{link.token}")
    assert page.status_code == 200 and "Pay with M-Pesa" in page.text and sale.account_ref in page.text
    t = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = anon.post(f"/pay/{link.token}", data={"csrf": t, "phone": "+447700900123", "amount": "100"}, follow_redirects=True)
    assert "Safaricom" in r.text
    # reports, billing, CSV
    for url in ("/reports/advanced", "/reports/advanced?tab=aging", "/reports/advanced?tab=projects",
                "/reports/advanced?tab=team", "/reports/advanced?tab=messaging", "/billing"):
        assert c.get(url).status_code == 200, url
    csv_ = c.get("/reports/export/collections.csv")
    assert csv_.status_code == 200 and csv_.text.startswith("label,due,collected")
    r = post(c, "/billing/plan", {"code": "starter"}, "/billing")
    assert "Starter plan" in r.text
    assert c.get("/platform").status_code == 403
    monkeypatch.setattr(settings, "platform_admin_emails", ["a@jua.test"])
    assert c.get("/platform").status_code == 200
    # honeypot and duplicate email
    post(c, "/logout", {})
    r = post(c, "/signup", {"business_name": "X", "industry": "land", "name": "X", "email": "a@jua.test",
                            "password": "long-password-1", "agree": "1"}, "/signup")
    assert "already has an account" in r.text


def test_admin_resets_staff_password(client):
    c = client
    post(c, "/setup", {"business_name": "Acme", "paybill": "", "name": "Owner", "email": "o@acme.test",
                       "password": "long-password-1"}, "/setup")
    post(c, "/admin/users", {"name": "Staff", "email": "s@acme.test", "role": "staff", "password": "first-password"},
         "/admin/users")
    s = c.S()
    staff = s.scalar(select(m.User).where(m.User.email == "s@acme.test"))
    r = post(c, f"/admin/users/{staff.id}/password", {"password": "second-password"}, "/admin/users")
    assert "Temporary password set" in r.text
    post(c, "/logout", {})
    r = post(c, "/login", {"email": "s@acme.test", "password": "second-password", "next": "/"}, "/login")
    assert r.url.path == "/"
