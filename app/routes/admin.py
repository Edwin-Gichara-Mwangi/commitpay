"""Settings, users, audit log, reports, AI evaluation, data-protection tools and the test simulator."""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import AIProposal, AuditLog, ConsentRecord, Customer, Message, Sale, User, now
from ..security import ROLES, hash_password, new_token
from ..services import audit, automation, evaluation, inbox, mpesa, reports
from ..services.industries import INDUSTRIES
from ..web import business_of, csrf_protect, current_user, flash, render, require
from .core import money, owned

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/admin/settings")
def settings_form(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    biz = business_of(user, db)
    return render(request, "admin/settings.html", db, b=biz, base=settings.public_base_url,
                  daraja_ready=bool(settings.mpesa_consumer_key), wa_ready=bool(settings.whatsapp_token),
                  ai_ready=bool(settings.anthropic_api_key), ai_model=settings.ai_model,
                  sms_ready=bool(settings.at_api_key), industries=INDUSTRIES)


@router.post("/admin/settings")
def settings_save(request: Request, name: str = Form(...), paybill: str = Form(""), timezone: str = Form(...),
                  whatsapp_phone_number_id: str = Form(""), reminder_offsets: str = Form(...),
                  quiet_start: int = Form(...), quiet_end: int = Form(...), max_messages_per_day: int = Form(...),
                  max_messages_per_week: int = Form(...), max_followups_per_inquiry: int = Form(...),
                  followup_interval_days: int = Form(...), commitment_grace_days: int = Form(...),
                  cost_utility: str = Form(...), cost_marketing: str = Form(...), retention_days: int = Form(...),
                  cost_sms: str = Form("0.80"), sms_fallback_enabled: str = Form(""), send_receipts: str = Form(""),
                  optout_review_enabled: str = Form(""), evidence_link_days: int = Form(7),
                  evidence_retention_days: int = Form(180),
                  user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    b = business_of(user, db)
    try:
        offsets = sorted({int(x) for x in reminder_offsets.replace(" ", "").split(",") if x})
    except ValueError:
        raise HTTPException(400, "Reminder offsets must be whole numbers, e.g. -3,0,3,7")
    if not all(0 <= h <= 23 for h in (quiet_start, quiet_end)):
        raise HTTPException(400, "Quiet hours must be 0-23")
    before = {"offsets": b.reminder_offsets, "per_day": b.max_messages_per_day, "cap": b.max_followups_per_inquiry}
    b.name, b.paybill, b.timezone = name.strip(), paybill.strip() or None, timezone
    b.whatsapp_phone_number_id = whatsapp_phone_number_id.strip() or None
    b.reminder_offsets, b.quiet_start, b.quiet_end = offsets, quiet_start, quiet_end
    b.max_messages_per_day, b.max_messages_per_week = max(0, max_messages_per_day), max(0, max_messages_per_week)
    b.max_followups_per_inquiry, b.followup_interval_days = max(0, max_followups_per_inquiry), max(1, followup_interval_days)
    b.commitment_grace_days = max(0, commitment_grace_days)
    b.cost_utility, b.cost_marketing = money(cost_utility), money(cost_marketing)
    b.retention_days = max(30, retention_days)
    b.cost_sms = money(cost_sms)
    b.sms_fallback_enabled, b.send_receipts = bool(sms_fallback_enabled), bool(send_receipts)
    if bool(optout_review_enabled) != b.optout_review_enabled and user.role != "owner":
        raise HTTPException(403, "Only the owner can switch the opt-out review workflow (needs legal review).")
    b.optout_review_enabled = bool(optout_review_enabled)
    b.evidence_link_days = min(30, max(1, evidence_link_days))
    b.evidence_retention_days = max(30, evidence_retention_days)
    audit.log(db, b.id, "settings.update", "business", b.id, {"before": before, "offsets": offsets}, user=user)
    db.commit()
    flash(request, "Settings saved. New reminder offsets apply to sales created from now on.")
    return RedirectResponse("/admin/settings", 303)


@router.post("/admin/settings/rotate-callback")
def rotate_callback(request: Request, user: User = Depends(require("owner")), db: Session = Depends(get_db)):
    b = business_of(user, db)
    b.callback_token = new_token(24)
    audit.log(db, b.id, "settings.rotate_callback", "business", b.id, user=user)
    db.commit()
    flash(request, "Callback URL changed. Register the new URLs with Daraja.", "warn")
    return RedirectResponse("/admin/settings", 303)


@router.post("/admin/mpesa/register")
def mpesa_register(request: Request, user: User = Depends(require("owner")), db: Session = Depends(get_db)):
    b = business_of(user, db)
    try:
        r = mpesa.DarajaClient().register_urls(b)
        flash(request, f"Daraja: {r.get('ResponseDescription', r)}")
    except Exception as e:  # network/credential problems shown to the owner
        flash(request, f"Daraja registration failed: {e}", "err")
    return RedirectResponse("/admin/settings", 303)


# ------------------------------------------------------------------ users

@router.get("/admin/users")
def users(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    rows = db.scalars(select(User).where(User.business_id == user.business_id).order_by(User.name)).all()
    return render(request, "admin/users.html", db, rows=rows, roles=ROLES)


@router.post("/admin/users")
def user_create(request: Request, name: str = Form(...), email: str = Form(...), role: str = Form(...),
                password: str = Form(...), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if role not in ROLES or (role == "owner" and user.role != "owner"):
        raise HTTPException(403, "Not allowed to grant that role")
    if len(password) < 10:
        flash(request, "Password must be at least 10 characters.", "err")
        return RedirectResponse("/admin/users", 303)
    from ..services.billing import can_add_user, plan_of
    if not can_add_user(db, business_of(user, db)):
        flash(request, f"Your {plan_of(business_of(user, db)).name} plan allows "
                       f"{plan_of(business_of(user, db)).max_users} active users. Upgrade in Billing.", "err")
        return RedirectResponse("/admin/users", 303)
    if db.scalar(select(User).where(User.email == email.strip().lower())):
        flash(request, "That email is already in use.", "err")
        return RedirectResponse("/admin/users", 303)
    u = User(business_id=user.business_id, name=name.strip(), email=email.strip().lower(), role=role,
             password_hash=hash_password(password))
    db.add(u)
    db.flush()
    audit.log(db, user.business_id, "user.create", "user", u.id, {"role": role}, user=user)
    db.commit()
    return RedirectResponse("/admin/users", 303)


@router.post("/admin/users/{uid}")
def user_update(uid: int, request: Request, role: str = Form(...), active: str = Form(""),
                user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = owned(db, User, uid, user)
    if role not in ROLES or ((role == "owner" or u.role == "owner") and user.role != "owner"):
        raise HTTPException(403, "Only an owner can change owner accounts")
    if u.id == user.id and (role != user.role or not active):
        flash(request, "You cannot change your own role or deactivate yourself.", "err")
        return RedirectResponse("/admin/users", 303)
    u.role, u.active = role, bool(active)
    audit.log(db, user.business_id, "user.update", "user", u.id, {"role": role, "active": u.active}, user=user)
    db.commit()
    return RedirectResponse("/admin/users", 303)


@router.post("/admin/users/{uid}/password")
def user_reset_password(uid: int, request: Request, password: str = Form(...), user: User = Depends(require("admin")),
                        db: Session = Depends(get_db)):
    u = owned(db, User, uid, user)
    if u.role == "owner" and user.role != "owner":
        raise HTTPException(403, "Only an owner can reset an owner's password")
    if len(password) < 10:
        flash(request, "Temporary password must be at least 10 characters.", "err")
        return RedirectResponse("/admin/users", 303)
    u.password_hash, u.failed_logins, u.locked_until = hash_password(password), 0, None
    audit.log(db, user.business_id, "user.password_reset", "user", u.id, user=user)
    db.commit()
    flash(request, f"Temporary password set for {u.name}. Ask them to change it under their name (top right).")
    return RedirectResponse("/admin/users", 303)


@router.get("/account")
def account(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "admin/account.html", db)


@router.post("/account/password")
def change_password(request: Request, current: str = Form(...), new: str = Form(...),
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    from ..security import verify_password
    if not verify_password(current, user.password_hash) or len(new) < 10:
        flash(request, "Current password wrong, or new password shorter than 10 characters.", "err")
        return RedirectResponse("/account", 303)
    user.password_hash = hash_password(new)
    audit.log(db, user.business_id, "user.password", "user", user.id, user=user)
    db.commit()
    flash(request, "Password changed.")
    return RedirectResponse("/account", 303)


# ------------------------------------------------------------------ audit & reports

@router.get("/admin/audit")
def audit_view(request: Request, entity: str = "", entity_id: int | None = None,
               user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    q = select(AuditLog).where(AuditLog.business_id == user.business_id)
    if entity:
        q = q.where(AuditLog.entity == entity)
    if entity_id:
        q = q.where(AuditLog.entity_id == entity_id)
    rows = db.scalars(q.order_by(AuditLog.at.desc()).limit(300)).all()
    return render(request, "admin/audit.html", db, rows=rows, entity=entity)


@router.get("/reports")
def report(request: Request, start: str = "", end: str = "", user: User = Depends(require("staff")),
           db: Session = Depends(get_db)):
    today = dt.date.today()
    s = dt.date.fromisoformat(start) if start else today - dt.timedelta(days=30)
    e = dt.date.fromisoformat(end) if end else today
    biz = business_of(user, db)
    props = db.scalars(select(AIProposal).where(AIProposal.business_id == biz.id,
                                                AIProposal.final_category.is_not(None))).all()
    ev = evaluation.evaluate([(p.final_category, p.category) for p in props])
    return render(request, "admin/reports.html", db, m=reports.pilot_metrics(db, biz, s, e), ev=ev,
                  start=s, end=e)


# ------------------------------------------------------------------ data protection

@router.get("/customers/{cid}/export")
def export_customer(cid: int, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """Data-subject access request: everything held about one customer."""
    c = owned(db, Customer, cid, user)
    data = {
        "customer": {"name": c.name, "phone": c.phone, "email": c.email, "national_id": c.national_id,
                     "country": c.country, "consent_given": c.consent_given, "created_at": str(c.created_at)},
        "consents": [{"action": r.action, "source": r.source, "at": str(r.at)} for r in
                     db.scalars(select(ConsentRecord).where(ConsentRecord.customer_id == c.id))],
        "accounts": [{"ref": s.account_ref, "plot": s.plot.label, "price": str(s.price),
                      "payments": [{"id": p.trans_id, "amount": str(p.amount), "at": str(p.trans_time)} for p in s.payments]}
                     for s in c.sales],
        "messages": [{"dir": m.direction, "body": m.body, "at": str(m.at)} for m in
                     db.scalars(select(Message).where(Message.customer_id == c.id))],
    }
    audit.log(db, user.business_id, "customer.export", "customer", c.id, user=user)
    db.commit()
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="customer-{c.id}.json"'})


@router.post("/customers/{cid}/erase")
def erase_customer(cid: int, request: Request, confirm: str = Form(...), user: User = Depends(require("owner")),
                   db: Session = Depends(get_db)):
    """Erase personal data. Accounts with financial history are anonymised, not deleted, because payment
    records must be kept for the statutory period."""
    c = owned(db, Customer, cid, user)
    if confirm != "ERASE":
        flash(request, "Type ERASE to confirm.", "err")
        return RedirectResponse(f"/customers/{cid}", 303)
    if any(s.status == "active" and s.payments for s in c.sales):
        flash(request, "This customer has an open account with a balance; personal data is still needed.", "err")
        return RedirectResponse(f"/customers/{cid}", 303)
    c.name, c.name_norm = f"Erased customer #{c.id}", f"erased-{c.id}"
    c.phone = c.email = c.national_id = None
    c.notes, c.deleted, c.automation_halted, c.consent_given = None, True, True, False
    for m in db.scalars(select(Message).where(Message.customer_id == c.id)):
        m.body = "[erased]"
    audit.log(db, user.business_id, "customer.erase", "customer", c.id, user=user)
    db.commit()
    flash(request, "Personal data erased.")
    return RedirectResponse("/clients", 303)


# ------------------------------------------------------------------ automation & simulator

@router.post("/admin/tick")
def run_tick(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    out = automation.tick(db)
    flash(request, "Automation run: " + json.dumps(out.get(business_of(user, db).slug, {})))
    return RedirectResponse(request.headers.get("referer") or "/", 303)


@router.get("/simulator")
def simulator(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if settings.mpesa_env == "production":
        raise HTTPException(404)
    sales = db.scalars(select(Sale).where(Sale.business_id == user.business_id, Sale.status == "active")).all()
    custs = db.scalars(select(Customer).where(Customer.business_id == user.business_id,
                                              Customer.deleted.is_(False))).all()
    from ..models import PaymentRequest
    prs = db.scalars(select(PaymentRequest).where(PaymentRequest.business_id == user.business_id,
                                                  PaymentRequest.status == "pending")
                     .order_by(PaymentRequest.created_at.desc())).all()
    return render(request, "admin/simulator.html", db, sales=sales, custs=custs, prs=prs)


@router.post("/simulator/payment")
def sim_payment(request: Request, account_ref: str = Form(...), amount: str = Form(...),
                user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if settings.mpesa_env == "production":
        raise HTTPException(404)
    b = business_of(user, db)
    payload = {"TransactionType": "Pay Bill", "TransID": "SIM" + new_token(5).upper()[:7],
               "TransTime": (now() + dt.timedelta(hours=3)).strftime("%Y%m%d%H%M%S"), "TransAmount": amount,
               "BusinessShortCode": b.paybill or "", "BillRefNumber": account_ref, "MSISDN": "2547 ***** 000",
               "FirstName": "SIMULATED"}
    v = mpesa.validate(db, b, payload)
    if v["ResultCode"] != "0":
        flash(request, f"Validation rejected the payment ({v['ResultDesc']}). With a real Paybill the "
                       "customer's money would not move.", "warn")
        return RedirectResponse("/simulator", 303)
    mpesa.confirm(db, b, payload)
    flash(request, f"Simulated M-Pesa payment {payload['TransID']} of KES {amount} to '{account_ref}'.")
    return RedirectResponse("/simulator", 303)


@router.post("/simulator/unmatched")
def sim_unmatched(request: Request, account_ref: str = Form(...), amount: str = Form(...),
                  user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """Confirmation without validation (e.g. External Validation not enabled on the Paybill)."""
    if settings.mpesa_env == "production":
        raise HTTPException(404)
    b = business_of(user, db)
    mpesa.confirm(db, b, {"TransID": "SIM" + new_token(5).upper()[:7], "TransAmount": amount,
                          "BusinessShortCode": b.paybill or "", "BillRefNumber": account_ref,
                          "TransTime": (now() + dt.timedelta(hours=3)).strftime("%Y%m%d%H%M%S")})
    flash(request, "Simulated confirmation sent (no validation step).")
    return RedirectResponse("/simulator", 303)


@router.post("/simulator/whatsapp")
def sim_whatsapp(request: Request, customer_id: int = Form(...), text: str = Form(...),
                 user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if settings.mpesa_env == "production":
        raise HTTPException(404)
    c = owned(db, Customer, customer_id, user)
    _, prop = inbox.receive(db, business_of(user, db), phone=c.phone, text=text, external_id="sim-" + new_token(8))
    db.commit()
    flash(request, f"Reply received and interpreted as '{prop.category}' ({prop.confidence:.0%}).")
    return RedirectResponse(f"/inbox/{prop.id}", 303)
