"""Today list, dashboard, projects/plots/plans, inquiry and client sections, customer records."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import (AIProposal, Commitment, ConsentRecord, Customer, Inquiry, Message, Notification,
                      PaymentPlan, Plot, Project, Sale, User)
from ..security import mask_phone
from ..services import accounts, audit, customers, priority, reports
from ..web import business_of, csrf_protect, current_user, flash, render, require

router = APIRouter(dependencies=[Depends(csrf_protect)])


def owned(db: Session, model, oid: int, user: User):
    obj = db.get(model, oid)
    if not obj or obj.business_id != user.business_id:
        raise HTTPException(404, "Not found")
    return obj


def money(v: str | None, field: str = "amount") -> Decimal | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        d = Decimal(str(v).replace(",", "").replace("KES", "").strip())
    except InvalidOperation:
        raise HTTPException(400, f"Invalid {field}")
    if d < 0:
        raise HTTPException(400, f"{field} cannot be negative")
    return d


# ------------------------------------------------------------------ today & dashboard

@router.get("/")
def today(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    biz = business_of(user, db)
    data = priority.daily_list(db, biz)
    notes = db.scalars(select(Notification).where(Notification.business_id == biz.id, Notification.read.is_(False))
                       .order_by(Notification.priority, Notification.at.desc()).limit(15)).all()
    from ..services import billing
    return render(request, "today.html", db, data=data, notes=notes, summarize=accounts.summarize,
                  checklist=onboarding(db, biz), standing=billing.standing(db, biz))


def onboarding(db: Session, biz) -> list[tuple[str, bool, str]] | None:
    """Self-service set-up checklist; hidden once everything is done."""
    from ..services.industries import vocab
    T = vocab(biz)
    has = lambda model: db.scalar(select(model.id).where(model.business_id == biz.id).limit(1)) is not None
    items = [(f"Add a {T['project'].lower()}", has(Project), "/projects"),
             (f"Add {T['items'].lower()} with prices", has(Plot), "/projects"),
             ("Add payment plans (or use the standard ones for your industry)", has(PaymentPlan), "/projects"),
             ("Enter your M-Pesa Paybill and register the callback URLs", bool(biz.paybill), "/admin/settings"),
             ("Connect your WhatsApp Business number", bool(biz.whatsapp_phone_number_id), "/admin/settings"),
             ("Record your first customer, with their consent", has(Customer), "/inquiries/new"),
             ("Invite your team", db.scalar(select(func.count(User.id)).where(User.business_id == biz.id)) > 1,
              "/admin/users")]
    return None if all(done for _, done, _ in items) else items


@router.get("/dashboard")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "dashboard.html", db, d=reports.dashboard(db, business_of(user, db)))


@router.get("/notifications")
def notifications(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Notification).where(Notification.business_id == user.business_id)
                      .order_by(Notification.read, Notification.priority, Notification.at.desc()).limit(200)).all()
    return render(request, "notifications.html", db, rows=rows)


@router.post("/notifications/{nid}/read")
def notification_read(nid: int, user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    n = owned(db, Notification, nid, user)
    n.read = True
    db.commit()
    return RedirectResponse(n.link or "/notifications", 303)


@router.post("/notifications/read-all")
def notifications_read_all(user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    for n in db.scalars(select(Notification).where(Notification.business_id == user.business_id,
                                                   Notification.read.is_(False))):
        n.read = True
    db.commit()
    return RedirectResponse("/notifications", 303)


# ------------------------------------------------------------------ projects, plots, plans

@router.get("/projects")
def projects(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Project).where(Project.business_id == user.business_id).order_by(Project.name)).all()
    return render(request, "projects/list.html", db, rows=rows)


@router.post("/projects")
def project_create(request: Request, name: str = Form(...), code: str = Form(...), location: str = Form(""),
                   user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    code = accounts.normalize_ref(code)[:4]
    if len(code) < 2:
        flash(request, "Project code must be 2-4 letters/numbers (used in account numbers).", "err")
        return RedirectResponse("/projects", 303)
    if db.scalar(select(Project).where(Project.business_id == user.business_id, Project.code == code)):
        flash(request, f"Code {code} is already used.", "err")
        return RedirectResponse("/projects", 303)
    p = Project(business_id=user.business_id, name=name.strip(), code=code, location=location.strip() or None)
    db.add(p)
    db.flush()
    audit.log(db, user.business_id, "project.create", "project", p.id, {"name": p.name}, user=user)
    db.commit()
    return RedirectResponse(f"/projects/{p.id}", 303)


@router.get("/projects/{pid}")
def project_view(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = owned(db, Project, pid, user)
    return render(request, "projects/view.html", db, p=p)


@router.post("/projects/{pid}/plots")
def plot_create(pid: int, request: Request, numbers: str = Form(...), price: str = Form(...), size: str = Form(""),
                user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """Add one plot, a comma-separated list, or a range like 1-20."""
    p = owned(db, Project, pid, user)
    price_d = money(price, "price")
    nums = []
    for part in numbers.split(","):
        part = part.strip()
        if "-" in part and all(x.strip().isdigit() for x in part.split("-", 1)):
            a, b = (int(x) for x in part.split("-", 1))
            nums += [str(i) for i in range(a, b + 1)][:500]
        elif part:
            nums.append(part)
    existing = {pl.number for pl in p.plots}
    added = 0
    for n in nums:
        if n in existing:
            continue
        db.add(Plot(business_id=user.business_id, project_id=p.id, number=n, price=price_d, size=size or None))
        added += 1
    audit.log(db, user.business_id, "plots.create", "project", p.id, {"count": added, "price": price_d}, user=user)
    db.commit()
    flash(request, f"{added} plot(s) added.")
    return RedirectResponse(f"/projects/{pid}", 303)


@router.post("/plots/{plot_id}")
def plot_update(plot_id: int, request: Request, price: str = Form(...), status: str = Form(...),
                user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    pl = owned(db, Plot, plot_id, user)
    if status not in ("available", "reserved", "sold"):
        raise HTTPException(400, "bad status")
    before = {"price": pl.price, "status": pl.status}
    pl.price, pl.status = money(price, "price"), status
    audit.log(db, user.business_id, "plot.update", "plot", pl.id, {"before": before, "after": {"price": pl.price,
                                                                                            "status": status}}, user=user)
    db.commit()
    return RedirectResponse(f"/projects/{pl.project_id}", 303)


@router.post("/projects/{pid}/plans")
def plan_create(pid: int, request: Request, name: str = Form(...), months: int = Form(0),
                min_deposit: str = Form(""), min_deposit_pct: str = Form(""), price: str = Form(""),
                markup_pct: str = Form("0"), kind: str = Form("monthly"), milestones: str = Form(""),
                user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    p = owned(db, Project, pid, user)
    if not 0 <= months <= 120:
        raise HTTPException(400, "months must be 0-120")
    ms = None
    if kind == "milestones":
        # "Deposit:60:0, On delivery:40:30"  ->  label : percent : days after start
        try:
            ms = [{"label": a.strip(), "pct": float(b), "days": int(c)}
                  for a, b, c in (part.rsplit(":", 2) for part in milestones.split(",") if part.strip())]
        except ValueError:
            raise HTTPException(400, "Milestones must look like: Deposit:60:0, On delivery:40:30")
        if not ms or abs(sum(m["pct"] for m in ms) - 100) > 1e-9:
            flash(request, "Milestone percentages must add up to 100.", "err")
            return RedirectResponse(f"/projects/{pid}", 303)
        months = 0
    elif kind != "monthly":
        raise HTTPException(400, "bad plan kind")
    if not min_deposit and not min_deposit_pct and kind == "monthly":
        flash(request, "Give a minimum deposit amount or percentage.", "err")
        return RedirectResponse(f"/projects/{pid}", 303)
    plan = PaymentPlan(business_id=user.business_id, project_id=p.id, name=name.strip(), months=months,
                       min_deposit=money(min_deposit, "minimum deposit") or Decimal(0), price=money(price, "price"),
                       min_deposit_pct=money(min_deposit_pct, "deposit %"), kind=kind, milestones=ms,
                       markup_pct=money(markup_pct, "markup") or Decimal(0))
    db.add(plan)
    db.flush()
    audit.log(db, user.business_id, "plan.create", "payment_plan", plan.id,
              {"name": plan.name, "months": months, "min_deposit": plan.min_deposit}, user=user)
    db.commit()
    return RedirectResponse(f"/projects/{pid}", 303)


@router.post("/plans/{plan_id}/toggle")
def plan_toggle(plan_id: int, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    plan = owned(db, PaymentPlan, plan_id, user)
    plan.active = not plan.active
    audit.log(db, user.business_id, "plan.toggle", "payment_plan", plan.id, {"active": plan.active}, user=user)
    db.commit()
    return RedirectResponse(f"/projects/{plan.project_id}", 303)


# ------------------------------------------------------------------ inquiry section

@router.get("/inquiries")
def inquiries(request: Request, tab: str = "prospects", user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    q = select(Inquiry).where(Inquiry.business_id == user.business_id)
    if tab == "existing":
        q = q.where(Inquiry.status == "open", Inquiry.is_existing_client.is_(True))
    elif tab == "closed":
        q = q.where(Inquiry.status == "closed")
    else:
        q = q.where(Inquiry.status == "open", Inquiry.is_existing_client.is_(False))
    rows = db.scalars(q.order_by(Inquiry.stage == "ready_to_pay", Inquiry.updated_at.desc())).all()
    rows = sorted(rows, key=lambda i: (i.stage != "ready_to_pay", -(i.updated_at.timestamp())))
    return render(request, "customers/inquiries.html", db, rows=rows, tab=tab)


@router.get("/inquiries/new")
def inquiry_form(request: Request, customer_id: int | None = None, user: User = Depends(require("staff")),
                 db: Session = Depends(get_db)):
    projects_ = db.scalars(select(Project).where(Project.business_id == user.business_id)).all()
    cust = owned(db, Customer, customer_id, user) if customer_id else None
    return render(request, "customers/inquiry_new.html", db, projects=projects_, cust=cust,
                  consent_wording=customers.CONSENT_WORDING)


@router.post("/inquiries")
def inquiry_create(request: Request, name: str = Form(""), phone: str = Form(""), email: str = Form(""),
                   national_id: str = Form(""), country: str = Form(""), timezone: str = Form("Africa/Nairobi"),
                   project_id: str = Form(""), plot_id: str = Form(""), source: str = Form(""),
                   stage: str = Form("new"), notes: str = Form(""), consent: str = Form(""),
                   consent_source: str = Form(""), use_customer_id: str = Form(""),
                   user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    if stage not in ("new", "site_visit", "quoted", "ready_to_pay"):
        raise HTTPException(400, "bad stage")
    if not use_customer_id and (not name.strip() or not phone.strip()):
        flash(request, "Name and phone number are required.", "err")
        return RedirectResponse("/inquiries/new", 303)
    if project_id:
        owned(db, Project, int(project_id), user)
    if plot_id:
        owned(db, Plot, int(plot_id), user)
    biz = business_of(user, db)
    inq, info = customers.open_inquiry(
        db, user.business_id, use_customer_id=use_customer_id or None, user=user,
        customer_data={"name": name, "phone": phone, "email": email, "national_id": national_id, "country": country,
                       "timezone": timezone, "consent": bool(consent),
                       "consent_source": consent_source or "captured by staff"},
        project_id=int(project_id) if project_id else None, plot_id=int(plot_id) if plot_id else None,
        source=source or None, stage=stage, notes=notes or None, followup_days=biz.followup_interval_days)
    db.commit()
    if info["existing_client"]:
        flash(request, f"{inq.customer.name} is an existing client. The inquiry was recorded under their client "
                       "record (existing-clients section); no duplicate was created.", "warn")
    elif info["reused"]:
        flash(request, f"Matched existing customer {inq.customer.name}; inquiry added to their record.", "warn")
    else:
        flash(request, "Inquiry recorded.")
    return RedirectResponse(f"/inquiries/{inq.id}", 303)


@router.get("/inquiries/{iid}")
def inquiry_view(iid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    inq = owned(db, Inquiry, iid, user)
    projects_ = db.scalars(select(Project).where(Project.business_id == user.business_id)).all()
    return render(request, "customers/inquiry_view.html", db, inq=inq, projects=projects_,
                  today=dt.date.today())


@router.post("/inquiries/{iid}/stage")
def inquiry_stage(iid: int, request: Request, stage: str = Form(...), quoted_amount: str = Form(""),
                  site_visit_date: str = Form(""), notes: str = Form(""),
                  user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    inq = owned(db, Inquiry, iid, user)
    if inq.status != "open":
        raise HTTPException(400, "Inquiry is closed")
    if stage not in ("new", "site_visit", "quoted", "ready_to_pay", "lost"):
        raise HTTPException(400, "bad stage")
    before = inq.stage
    if quoted_amount:
        inq.quoted_amount = money(quoted_amount, "quote")
    if site_visit_date:
        inq.site_visit_date = dt.date.fromisoformat(site_visit_date)
    if notes:
        inq.notes = ((inq.notes or "") + f"\n[{dt.date.today()}] {notes}").strip()
    if stage == "ready_to_pay" and before != "ready_to_pay":
        customers.mark_ready_to_pay(db, inq, user=user)
    elif stage == "lost":
        inq.stage, inq.status, inq.closed_reason, inq.next_followup_at = "lost", "closed", "lost", None
    else:
        inq.stage = stage
    audit.log(db, user.business_id, "inquiry.stage", "inquiry", inq.id, {"from": before, "to": stage}, user=user)
    db.commit()
    return RedirectResponse(f"/inquiries/{iid}", 303)


# ------------------------------------------------------------------ client section

@router.get("/clients")
def clients(request: Request, status: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    sales = db.scalars(select(Sale).where(Sale.business_id == user.business_id, Sale.status != "cancelled")
                       .order_by(Sale.created_at.desc())).all()
    rows = [accounts.summarize(s) for s in sales if s.payments]
    awaiting = [s for s in sales if not s.payments]
    counts = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    if status:
        rows = [r for r in rows if r.status == status or (status == "arrears" and r.arrears > 0)]
    return render(request, "customers/clients.html", db, rows=rows, counts=counts, status=status, awaiting=awaiting)


# ------------------------------------------------------------------ customer record

@router.get("/customers")
def customer_search(request: Request, q: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = []
    if q.strip():
        rows = [m["customer"] for m in customers.find_matches(db, user.business_id, phone=q, email=q, national_id=q)]
        like = db.scalars(select(Customer).where(Customer.business_id == user.business_id, Customer.deleted.is_(False),
                                                 Customer.name_norm.contains(q.strip().lower())).limit(50)).all()
        sale = db.scalar(select(Sale).where(Sale.business_id == user.business_id,
                                            Sale.account_ref == accounts.normalize_ref(q)))
        rows += [c for c in like if c not in rows] + ([sale.customer] if sale and sale.customer not in rows else [])
    return render(request, "customers/search.html", db, rows=rows, q=q)


@router.get("/api/customers/lookup")
def customer_lookup(phone: str = "", email: str = "", national_id: str = "", name: str = "",
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Live existing-customer detection while staff type a new inquiry."""
    ms = customers.find_matches(db, user.business_id, phone=phone, email=email, national_id=national_id, name=name)
    return JSONResponse([{"id": m["customer"].id, "name": m["customer"].name,
                          "phone": mask_phone(m["customer"].phone), "matched_on": m["matched_on"],
                          "strong": m["strong"], "is_client": m["is_client"],
                          "sales": [s.account_ref for s in m["customer"].sales]} for m in ms[:5]])


@router.get("/customers/{cid}")
def customer_view(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    msgs = db.scalars(select(Message).where(Message.customer_id == c.id).order_by(Message.at.desc()).limit(50)).all()
    consents = db.scalars(select(ConsentRecord).where(ConsentRecord.customer_id == c.id)
                          .order_by(ConsentRecord.at.desc())).all()
    props = db.scalars(select(AIProposal).where(AIProposal.customer_id == c.id, AIProposal.status == "pending")).all()
    return render(request, "customers/view.html", db, c=c, msgs=msgs, consents=consents, props=props,
                  history=reports.commitment_history(db, c), summarize=accounts.summarize,
                  consent_wording=customers.CONSENT_WORDING)


@router.post("/customers/{cid}")
def customer_update(cid: int, request: Request, name: str = Form(...), phone: str = Form(""), email: str = Form(""),
                    country: str = Form(""), timezone: str = Form("Africa/Nairobi"), preferred_hour: str = Form(""),
                    notes: str = Form(""), preferred_channel: str = Form("whatsapp"),
                    user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    if preferred_channel not in ("whatsapp", "sms"):
        raise HTTPException(400, "bad channel")
    c.preferred_channel = preferred_channel
    from ..security import normalize_name
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(timezone)
    except Exception:
        raise HTTPException(400, "Unknown time zone")
    changed = {k: True for k, new, old in (("name", name, c.name), ("phone", phone, c.phone), ("email", email, c.email))
               if (new or None) != (old or None)}
    c.name, c.name_norm = name.strip(), normalize_name(name)
    c.phone, c.email = phone, email
    c.country, c.timezone, c.notes = country or None, timezone, notes or None
    c.preferred_hour = int(preferred_hour) if preferred_hour.strip().isdigit() else None
    audit.log(db, user.business_id, "customer.update", "customer", c.id, {"changed": list(changed)}, user=user)
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse(f"/customers/{cid}", 303)


@router.post("/customers/{cid}/consent")
def customer_consent(cid: int, request: Request, action: str = Form(...), source: str = Form(""),
                     user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    if action not in ("given", "withdrawn", "restored"):
        raise HTTPException(400, "bad action")
    if action == "restored" and not source.strip():
        flash(request, "Say how the customer agreed to receive messages again.", "err")
        return RedirectResponse(f"/customers/{cid}", 303)
    customers.record_consent(db, c, action, source.strip() or "recorded by staff", user=user)
    if action == "restored":
        c.messaging_scope = "all"
    elif action == "withdrawn":
        c.messaging_scope = "none"
    db.commit()
    flash(request, f"Consent {action}.")
    return RedirectResponse(f"/customers/{cid}", 303)


@router.post("/customers/{cid}/commitments")
def commitment_add(cid: int, request: Request, amount: str = Form(...), due_date: str = Form(...),
                   sale_id: str = Form(""), note: str = Form(""), user: User = Depends(require("staff")),
                   db: Session = Depends(get_db)):
    """Record a commitment made by phone or in person."""
    c = owned(db, Customer, cid, user)
    sale = owned(db, Sale, int(sale_id), user) if sale_id else None
    amt = money(amount)
    if not amt:
        raise HTTPException(400, "amount required")
    cm = Commitment(business_id=user.business_id, customer_id=c.id, sale_id=sale.id if sale else None,
                    amount=amt, due_date=dt.date.fromisoformat(due_date),
                    baseline_paid=accounts.total_paid(sale) if sale else Decimal(0), note=note or "recorded by staff",
                    created_by=user.id)
    db.add(cm)
    db.flush()
    from ..services.automation import schedule_commitment_reminder
    schedule_commitment_reminder(db, cm)
    audit.log(db, user.business_id, "commitment.create", "commitment", cm.id, {"amount": amt, "manual": True}, user=user)
    db.commit()
    return RedirectResponse(f"/customers/{cid}", 303)


@router.post("/commitments/{cmid}/cancel")
def commitment_cancel(cmid: int, user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    cm = owned(db, Commitment, cmid, user)
    cm.status = "cancelled"
    audit.log(db, user.business_id, "commitment.cancel", "commitment", cm.id, user=user)
    db.commit()
    return RedirectResponse(f"/customers/{cm.customer_id}", 303)
