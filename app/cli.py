"""Command line:  python -m app.cli <command>

  init                 create tables
  seed-demo            create a demo business with projects, clients and payments (login admin@demo.co.ke / demo-password)
  tick                 run the automation engine once (use from cron if the in-process scheduler is off)
  backup [dir]         consistent SQLite backup (keeps the last 30)
  retention            apply the retention policy (erase message bodies of long-closed accounts)
  create-user EMAIL NAME ROLE BUSINESS_SLUG   (prompts for password)
"""
from __future__ import annotations

import datetime as dt
import getpass
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from .config import BASE_DIR, settings
from .db import SessionLocal, init_db
from . import models as m
from .security import hash_password


def seed_demo():
    from .services import accounts, customers, payments, inbox
    from .services.ai import RuleEngine
    init_db()
    db = SessionLocal()
    if db.scalar(select(m.Business).where(m.Business.slug == "demo")):
        print("demo business already exists")
        return
    b = m.Business(name="Savannah Plots Ltd (demo)", slug="demo", paybill="600999")
    from .services.billing import start_trial
    start_trial(b)
    db.add(b)
    db.flush()
    owner = m.User(business_id=b.id, email="admin@demo.co.ke", name="Demo Admin", role="owner",
                   password_hash=hash_password("demo-password"))
    staff = m.User(business_id=b.id, email="staff@demo.co.ke", name="Grace (staff)", role="staff",
                   password_hash=hash_password("demo-password"))
    db.add_all([owner, staff])
    p1 = m.Project(business_id=b.id, name="Kitengela Gardens", code="KTG", location="Kitengela, Kajiado")
    p2 = m.Project(business_id=b.id, name="Malindi Ocean View", code="MOV", location="Malindi, Kilifi")
    db.add_all([p1, p2])
    db.flush()
    for i in range(1, 31):
        db.add(m.Plot(business_id=b.id, project_id=p1.id, number=str(i), size="50x100", price=Decimal("650000")))
    for i in range(1, 21):
        db.add(m.Plot(business_id=b.id, project_id=p2.id, number=f"A{i}", size="1/8 acre", price=Decimal("1200000")))
    plans = [m.PaymentPlan(business_id=b.id, project_id=p1.id, name="Cash", months=0, min_deposit=Decimal("0")),
             m.PaymentPlan(business_id=b.id, project_id=p1.id, name="12 months", months=12, markup_pct=Decimal("10"),
                           min_deposit=Decimal("100000")),
             m.PaymentPlan(business_id=b.id, project_id=p1.id, name="24 months", months=24, markup_pct=Decimal("20"),
                           min_deposit=Decimal("100000")),
             m.PaymentPlan(business_id=b.id, project_id=p2.id, name="36 months", months=36, markup_pct=Decimal("25"),
                           min_deposit=Decimal("250000")),
             m.PaymentPlan(business_id=b.id, project_id=p2.id, name="6 months", months=6, markup_pct=Decimal("5"),
                           min_deposit=Decimal("200000"))]
    db.add_all(plans)
    db.flush()
    today = dt.date.today()
    # (name, phone, tz, project, plan, days since sale, instalments behind schedule)
    people = [
        ("Jane Wanjiru", "0712345678", "Africa/Nairobi", p1, plans[1], 200, 1),
        ("Peter Otieno", "+447700900123", "Europe/London", p1, plans[2], 150, 0),
        ("Mary Akinyi", "+19175550142", "America/New_York", p2, plans[3], 400, 2),
        ("Samuel Kiprop", "0722111222", "Africa/Nairobi", p1, plans[1], 70, 1),
        ("Fatuma Hassan", "+971501234567", "Asia/Dubai", p2, plans[4], 60, 0),
    ]
    n = 0
    for name, phone, tz, proj, plan, days_ago, behind in people:
        inq, _ = customers.open_inquiry(db, b.id, customer_data={"name": name, "phone": phone, "timezone": tz,
                                                                 "consent": True, "consent_source": "site visit form"},
                                        project_id=proj.id, source="site visit", stage="quoted", user=owner)
        plot = [pl for pl in proj.plots if pl.status == "available"][0]
        sale = accounts.create_sale(db, business_id=b.id, customer=inq.customer, plot=plot, plan=plan,
                                    start_date=today - dt.timedelta(days=days_ago), inquiry=inq, user=owner)
        due = [i for i in sale.installments if i.due_date <= today]
        for inst in due[:max(1, len(due) - behind)]:
            n += 1
            payments.record_payment(db, b, trans_id=f"QDEMO{n:05d}", amount=inst.amount, bill_ref=sale.account_ref,
                                    trans_time=dt.datetime.combine(inst.due_date, dt.time(9)),
                                    msisdn_masked="2547 ***** 000", payer_name=name.split()[0].upper())
    # A cash buyer who cleared
    inq, _ = customers.open_inquiry(db, b.id, customer_data={"name": "John Mwangi", "phone": "0733444555",
                                                             "consent": True, "consent_source": "office"},
                                    project_id=p1.id, user=owner)
    plot = [pl for pl in p1.plots if pl.status == "available"][0]
    sale = accounts.create_sale(db, business_id=b.id, customer=inq.customer, plot=plot, plan=plans[0],
                                start_date=today - dt.timedelta(days=10), inquiry=inq, user=owner)
    payments.record_payment(db, b, trans_id="QDEMOCASH1", amount=650000, bill_ref=sale.account_ref,
                            trans_time=dt.datetime.combine(today - dt.timedelta(days=10), dt.time(10)))
    # Prospects
    for name, phone, stage in [("Alice Njeri", "0700111333", "site_visit"), ("Brian Ouma", "+16475550111", "quoted"),
                               ("Wairimu Kamau", "0799888777", "new")]:
        customers.open_inquiry(db, b.id, customer_data={"name": name, "phone": phone, "consent": True,
                                                        "consent_source": "phone call"},
                               project_id=p2.id if stage == "quoted" else p1.id, source="facebook", stage=stage, user=staff)
    # Unmatched payment and some replies awaiting review
    payments.record_payment(db, b, trans_id="QDEMOUNM01", amount=32500, bill_ref="KTG2", payer_name="PETER")
    for phone, text in [("0712345678", "I will send 50,000 on Friday and clear the rest at the end of next month"),
                        ("+19175550142", "I already paid this month, code QDEMO00012"),
                        ("0722111222", "Please give me until the 15th, I was in hospital"),
                        ("0733444555", "Can I get my statement please"),
                        ("0700111333", "Yes I'm ready to pay the deposit, send me the paybill details"),
                        ("+447700900123", "I'll try to send 20k on Friday, hopefully"),
                        ("+971501234567", "Your office never answers the phone, very poor customer care"),
                        ("+16475550111", "Sorry, I'm no longer interested, I found another plot")]:
        inbox.receive(db, b, phone=phone, text=text, engine=RuleEngine())
    owner.is_platform_admin = True
    # A second business in another industry: same database, separate records
    from .services.industries import apply_presets
    f = m.Business(name="Mti Custom Furniture (demo)", slug="demo-furniture", paybill="600888", industry="furniture")
    start_trial(f)
    db.add(f)
    db.flush()
    fo = m.User(business_id=f.id, email="owner@mti.demo", name="Mti Owner", role="owner",
                password_hash=hash_password("demo-password"))
    db.add(fo)
    fp = m.Project(business_id=f.id, name="Living room", code="LR")
    db.add(fp)
    db.flush()
    for no, price in (("F-101", "85000"), ("F-102", "142000")):
        db.add(m.Plot(business_id=f.id, project_id=fp.id, number=no, size="3-seater sofa", price=Decimal(price)))
    db.flush()
    apply_presets(db, fp, user=fo)
    inq, _ = customers.open_inquiry(db, f.id, customer_data={"name": "Achieng Odhiambo", "phone": "0711987654",
                                                             "consent": True, "consent_source": "showroom"},
                                    project_id=fp.id, user=fo)
    plan = [pl for pl in fp.plans if pl.kind == "milestones"][0]
    fsale = accounts.create_sale(db, business_id=f.id, customer=inq.customer, plot=fp.plots[0], plan=plan,
                                 start_date=today - dt.timedelta(days=10), inquiry=inq, user=fo)
    payments.record_payment(db, f, trans_id="QDEMOFUR01", amount=fsale.installments[0].amount,
                            bill_ref=fsale.account_ref, trans_time=dt.datetime.combine(today - dt.timedelta(days=10),
                                                                                      dt.time(11)))
    db.commit()
    print("Demo business created. Log in as admin@demo.co.ke / demo-password (staff@demo.co.ke for a staff view; owner@mti.demo for the furniture business).")


def backup(target: str | None = None):
    if not settings.database_url.startswith("sqlite:///"):
        print("For PostgreSQL use pg_dump (see docs/DEPLOYMENT.md).")
        return
    src = settings.database_url.replace("sqlite:///", "")
    out_dir = Path(target or BASE_DIR / "backups")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"commitpay-{dt.datetime.now():%Y%m%d-%H%M%S}.db"
    with sqlite3.connect(src) as s, sqlite3.connect(dest) as d:
        s.backup(d)
    for old in sorted(out_dir.glob("commitpay-*.db"))[:-30]:
        old.unlink()
    print(f"backup written to {dest}")


def retention():
    db = SessionLocal()
    erased = 0
    for b in db.scalars(select(m.Business)):
        cutoff = m.now() - dt.timedelta(days=b.retention_days)
        for c in db.scalars(select(m.Customer).where(m.Customer.business_id == b.id)):
            sales_closed = all(s.status in ("cleared", "cancelled") and (s.cleared_at or s.updated_at) < cutoff
                               for s in c.sales)
            if c.sales and not sales_closed:
                continue
            if not c.sales and c.updated_at >= cutoff:
                continue
            for msg in db.scalars(select(m.Message).where(m.Message.customer_id == c.id, m.Message.at < cutoff,
                                                          m.Message.body != "[erased]")):
                msg.body = "[erased]"
                erased += 1
    from .services.cases import purge_old_evidence
    files = purge_old_evidence(db)
    db.commit()
    print(f"retention applied: {erased} message bodies erased, {files} evidence files deleted")


def main(argv=None):
    argv = argv or sys.argv[1:]
    cmd = argv[0] if argv else "help"
    if cmd == "init":
        init_db()
        print("tables created")
    elif cmd == "seed-demo":
        seed_demo()
    elif cmd == "tick":
        from .services.automation import tick
        init_db()
        db = SessionLocal()
        print(tick(db))
    elif cmd == "backup":
        backup(argv[1] if len(argv) > 1 else None)
    elif cmd == "retention":
        retention()
    elif cmd == "create-user" and len(argv) == 5:
        db = SessionLocal()
        b = db.scalar(select(m.Business).where(m.Business.slug == argv[4]))
        pw = getpass.getpass("Password: ")
        db.add(m.User(business_id=b.id, email=argv[1].lower(), name=argv[2], role=argv[3], password_hash=hash_password(pw)))
        db.commit()
        print("user created")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
