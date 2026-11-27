import datetime as dt
import os
from decimal import Decimal

os.environ.setdefault("SCHEDULER_INTERVAL_SECONDS", "0")
os.environ["ANTHROPIC_API_KEY"] = ""  # tests use the deterministic rule engine

import pytest
from sqlalchemy.orm import sessionmaker

from app.db import Base, make_engine
from app import models as m
from app.security import hash_password


@pytest.fixture()
def db():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


@pytest.fixture()
def biz(db):
    b = m.Business(name="Test Lands", slug="test", paybill="600999", quiet_start=23, quiet_end=0,
                   max_messages_per_day=5, max_messages_per_week=20)
    db.add(b)
    db.flush()
    u = m.User(business_id=b.id, email="admin@test", name="Admin", password_hash=hash_password("pw"), role="owner")
    db.add(u)
    p = m.Project(business_id=b.id, name="Kitengela Gardens", code="KTG", location="Kitengela")
    db.add(p)
    db.flush()
    plot = m.Plot(business_id=b.id, project_id=p.id, number="12", price=Decimal("24900"))
    plot2 = m.Plot(business_id=b.id, project_id=p.id, number="13", price=Decimal("200000"))
    plan = m.PaymentPlan(business_id=b.id, project_id=p.id, name="6 months", months=6, min_deposit=Decimal("4900"))
    db.add_all([plot, plot2, plan])
    db.flush()
    return {"b": b, "u": u, "project": p, "plot": plot, "plot2": plot2, "plan": plan}


@pytest.fixture()
def make_sale(db, biz):
    from app.services import accounts, customers

    def _make(name="Jane Wanjiru", phone="0712345678", plot=None, start=None, consent=True):
        inq, _ = customers.open_inquiry(db, biz["b"].id, customer_data={
            "name": name, "phone": phone, "consent": consent, "consent_source": "test"}, project_id=biz["project"].id)
        sale = accounts.create_sale(db, business_id=biz["b"].id, customer=inq.customer, plot=plot or biz["plot"],
                                    plan=biz["plan"], start_date=start or dt.date.today(), inquiry=inq)
        db.flush()
        return sale, inq
    return _make
