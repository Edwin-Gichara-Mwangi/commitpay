"""Later phases: M-Pesa prompts and payment links, subscription billing, self-service sign-up,
platform administration, advanced reports, industry presets."""
from __future__ import annotations

import csv
import datetime as dt
import io
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Business, Invoice, PaymentRequest, Project, Sale, User
from ..security import hash_password
from ..services import accounts, audit, billing, charts, reports, stk, whatsapp
from ..services.industries import INDUSTRIES, apply_presets
from ..web import business_of, csrf_protect, current_user, flash, render, require, require_platform
from .core import money, owned

router = APIRouter(dependencies=[Depends(csrf_protect)])
public = APIRouter()


# ------------------------------------------------------------------ M-Pesa prompts & payment links

@router.post("/sales/{sid}/stk")
def sale_stk(sid: int, request: Request, amount: str = Form(...), phone: str = Form(""),
             user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    try:
        pr = stk.request_payment(db, business_of(user, db), sale, money(amount), phone or sale.customer.phone or "",
                                 user=user)
        db.commit()
        flash(request, f"M-Pesa prompt sent to {pr.phone_masked}; the payment posts automatically when approved."
              if pr.status == "pending" else f"Prompt failed: {pr.result_desc}", "ok" if pr.status == "pending" else "err")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/sales/{sid}", 303)


@router.post("/sales/{sid}/payment-link")
def sale_link(sid: int, request: Request, send: str = Form(""), user: User = Depends(require("staff")),
              db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    biz = business_of(user, db)
    link = stk.get_or_create_link(db, sale, user=user)
    url = stk.link_url(link)
    if send:
        c = sale.customer
        msg = whatsapp.send_template(db, biz, c, "payment_link",
                                     [c.name.split()[0], sale.plot.label, url, f"{stk.suggested_amount(sale):,.0f}",
                                      biz.paybill or "-", sale.account_ref], user=user)
        flash(request, f"Payment link sent ({msg.channel})." if msg.status != "failed"
              else f"Could not send ({msg.error}). Share the link another way: {url}", "ok" if msg.status != "failed" else "warn")
    else:
        flash(request, f"Payment link (valid until {link.expires_at:%d %b %Y}): {url}")
    audit.log(db, biz.id, "payment_link", "sale", sale.id, {"sent": bool(send)}, user=user)
    db.commit()
    return RedirectResponse(f"/sales/{sid}", 303)


@router.get("/pay/{token}")
def pay_page(token: str, request: Request, db: Session = Depends(get_db)):
    link = stk.link_for_token(db, token)
    ctx = {"link": link, "token": token}
    if link:
        sale = link.sale
        s = accounts.summarize(sale)
        ctx.update(sale=sale, s=s, biz=db.get(Business, sale.business_id), suggested=stk.suggested_amount(sale),
                   first_name=sale.customer.name.split()[0],
                   recent=db.scalars(select(PaymentRequest).where(PaymentRequest.link_id == link.id)
                                     .order_by(PaymentRequest.created_at.desc()).limit(3)).all())
    resp = render(request, "later/pay_public.html", **ctx)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@router.post("/pay/{token}")
def pay_submit(token: str, request: Request, phone: str = Form(...), amount: str = Form(...),
               db: Session = Depends(get_db)):
    link = stk.link_for_token(db, token)
    if not link:
        raise HTTPException(404, "This payment link has expired.")
    try:
        pr = stk.request_payment(db, db.get(Business, link.business_id), link.sale, money(amount), phone,
                                 source="link", link=link)
        db.commit()
        if pr.status == "pending":
            flash(request, "Check your phone and enter your M-Pesa PIN to complete the payment.")
        else:
            flash(request, "We could not start the payment. Please try again or use the Paybill details below.", "err")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/pay/{token}", 303)


@public.post("/payments-api/stk/{token}")
async def stk_callback(token: str, request: Request, db: Session = Depends(get_db)):
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ResultCode": 1, "ResultDesc": "bad json"})
    return JSONResponse(stk.handle_callback(db, token, body))


# ------------------------------------------------------------------ billing

@router.get("/billing")
def billing_page(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    b = business_of(user, db)
    invoices = db.scalars(select(Invoice).where(Invoice.business_id == b.id).order_by(Invoice.created_at.desc())).all()
    db.commit()
    return render(request, "later/billing.html", db, u=billing.usage(db, b), standing=billing.standing(db, b),
                  plans=[p for p in billing.PLANS.values() if p.code != "trial"], invoices=invoices,
                  platform=settings.platform_name)


@router.post("/billing/plan")
def billing_plan(request: Request, code: str = Form(...), user: User = Depends(require("owner")),
                 db: Session = Depends(get_db)):
    try:
        billing.choose_plan(db, business_of(user, db), code, user)
        db.commit()
        flash(request, f"You are on the {billing.PLANS[code].name} plan. It is invoiced monthly in arrears.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/billing", 303)


@router.post("/billing/invoices/{iid}/pay")
def billing_pay(iid: int, request: Request, phone: str = Form(...), user: User = Depends(require("owner")),
                db: Session = Depends(get_db)):
    inv = owned(db, Invoice, iid, user)
    if inv.status != "open":
        raise HTTPException(400, "Invoice is not open")
    try:
        pr = stk.request_invoice_payment(db, inv, phone, user)
        user.phone = phone
        db.commit()
        flash(request, "Check your phone and enter your M-Pesa PIN." if pr.status == "pending"
              else f"Prompt failed: {pr.result_desc}", "ok" if pr.status == "pending" else "err")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/billing", 303)


@router.get("/billing/invoices/{iid}.pdf")
def invoice_pdf(iid: int, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table
    inv = owned(db, Invoice, iid, user)
    buf = io.BytesIO()
    st = getSampleStyleSheet()
    doc = SimpleDocTemplate(buf, pagesize=A4, title=inv.number)
    rows = [["Plan", billing.PLANS[inv.plan_code].name, f"KES {inv.base_fee:,.2f}"],
            ["Messages", f"{inv.messages_used} used, {inv.messages_included} included",
             f"KES {inv.overage_fee:,.2f}"], ["", "Total", f"KES {inv.total:,.2f}"]]
    doc.build([Paragraph(f"{settings.platform_name} invoice {inv.number}", st["Title"]),
               Paragraph(f"Billed to: {inv.business.name}<br/>Period: {inv.period_start:%d %b %Y} - "
                         f"{inv.period_end:%d %b %Y}<br/>Due: {inv.due_date:%d %b %Y}<br/>Status: {inv.status}",
                         st["Normal"]), Spacer(1, 12), Table(rows)])
    return Response(buf.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{inv.number}.pdf"'})


# ------------------------------------------------------------------ self-service sign-up

@router.get("/signup")
def signup_form(request: Request, db: Session = Depends(get_db)):
    if not settings.allow_signup:
        raise HTTPException(404)
    return render(request, "later/signup.html", industries=INDUSTRIES, platform=settings.platform_name,
                  trial_days=billing.TRIAL_DAYS)


@router.post("/signup")
def signup(request: Request, business_name: str = Form(...), industry: str = Form(...), name: str = Form(...),
           email: str = Form(...), password: str = Form(...), phone: str = Form(""), paybill: str = Form(""),
           website: str = Form(""), agree: str = Form(""), db: Session = Depends(get_db)):
    if not settings.allow_signup:
        raise HTTPException(404)
    if website:  # honeypot for bots
        return RedirectResponse("/login", 303)
    email = email.strip().lower()
    err = None
    if industry not in INDUSTRIES:
        err = "Choose your industry."
    elif len(password) < 10:
        err = "Use a password of at least 10 characters."
    elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        err = "Enter a valid email address."
    elif db.scalar(select(User).where(User.email == email)):
        err = "That email already has an account. Log in instead."
    elif paybill.strip() and db.scalar(select(Business).where(Business.paybill == paybill.strip())):
        err = "That Paybill is already registered. Contact support if it is yours."
    elif not agree:
        err = "Please accept the terms and the data protection obligations."
    if err:
        flash(request, err, "err")
        return RedirectResponse("/signup", 303)
    base = re.sub(r"[^a-z0-9]+", "-", business_name.lower()).strip("-")[:40] or "business"
    slug, i = base, 1
    while db.scalar(select(Business.id).where(Business.slug == slug)):
        i += 1
        slug = f"{base}-{i}"
    b = Business(name=business_name.strip(), slug=slug, paybill=paybill.strip() or None, industry=industry)
    billing.start_trial(b)
    db.add(b)
    db.flush()
    u = User(business_id=b.id, email=email, name=name.strip(), password_hash=hash_password(password), role="owner",
             phone=phone.strip() or None)
    db.add(u)
    db.flush()
    audit.log(db, b.id, "business.signup", "business", b.id, {"industry": industry}, user=u)
    db.commit()
    request.session.clear()
    request.session["uid"] = u.id
    flash(request, f"Welcome! Your {billing.TRIAL_DAYS}-day trial has started. Follow the checklist to get set up.")
    return RedirectResponse("/", 303)


# ------------------------------------------------------------------ platform administration

@router.get("/platform")
def platform(request: Request, user: User = Depends(require_platform), db: Session = Depends(get_db)):
    rows = billing.platform_overview(db)
    paying = [r for r in rows if r["b"].plan_code != "trial"]
    mrr = sum((billing.PLANS[r["b"].plan_code].monthly_fee for r in paying), 0)
    invoices = db.scalars(select(Invoice).order_by(Invoice.created_at.desc()).limit(50)).all()
    db.commit()
    return render(request, "later/platform.html", db, rows=rows, mrr=mrr, paying=len(paying), invoices=invoices)


@router.post("/platform/invoices/{iid}/paid")
def platform_mark_paid(iid: int, request: Request, ref: str = Form(...), user: User = Depends(require_platform),
                       db: Session = Depends(get_db)):
    inv = db.get(Invoice, iid)
    if not inv:
        raise HTTPException(404)
    try:
        billing.mark_paid(db, inv, ref, user)
        db.commit()
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse("/platform", 303)


@router.post("/platform/close-periods")
def platform_close(request: Request, user: User = Depends(require_platform), db: Session = Depends(get_db)):
    out = billing.run_billing(db)
    db.commit()
    flash(request, f"Billing run: {out['invoiced']} invoice(s) issued.")
    return RedirectResponse("/platform", 303)


# ------------------------------------------------------------------ advanced reports

def _period(start: str, end: str):
    today = dt.date.today()
    return (dt.date.fromisoformat(start) if start else today - dt.timedelta(days=90),
            dt.date.fromisoformat(end) if end else today)


@router.get("/reports/advanced")
def advanced(request: Request, tab: str = "collections", start: str = "", end: str = "",
             user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    b = business_of(user, db)
    s, e = _period(start, end)
    ctx = {"tab": tab, "start": s, "end": e}
    if tab == "aging":
        a = reports.aging(db, b)
        ctx.update(a=a, chart=charts.bars(a["labels"], [("Arrears", [x["arrears"] for x in a["buckets"]])],
                                          title="Arrears by days overdue"))
    elif tab == "projects":
        ctx.update(rows=reports.project_performance(db, b))
    elif tab == "team":
        ctx.update(rows=reports.team_activity(db, b, s, e))
    elif tab == "messaging":
        rows = reports.messaging_monthly(db, b)
        ctx.update(rows=rows, chart=charts.bars([r["label"] for r in rows], [("WhatsApp", [r["whatsapp"] for r in rows]),
                                                                            ("SMS", [r["sms"] for r in rows])],
                                                title="Messages sent per month", unit="messages"))
    else:
        ctx["tab"] = "collections"
        rows = reports.monthly_collections(db, b)
        ctx.update(rows=rows, chart=charts.bars([r["label"] for r in rows], [("Collected", [r["collected"] for r in rows]),
                                                                            ("Due", [r["due"] for r in rows])],
                                                title="Collected vs due, last 12 months"))
    return render(request, "later/reports_advanced.html", db, **ctx)


@router.get("/reports/export/{name}.csv")
def export_csv(name: str, start: str = "", end: str = "", user: User = Depends(require("staff")),
               db: Session = Depends(get_db)):
    b = business_of(user, db)
    s, e = _period(start, end)
    if name == "collections":
        rows = [{k: v for k, v in r.items() if k != "month"} for r in reports.monthly_collections(db, b)]
    elif name == "aging":
        rows = [{k: v for k, v in r.items() if k != "sale_id"} for r in reports.aging(db, b)["detail"]]
    elif name == "projects":
        rows = reports.project_performance(db, b)
    elif name == "team":
        rows = reports.team_activity(db, b, s, e)
    elif name == "messaging":
        rows = reports.messaging_monthly(db, b)
    else:
        raise HTTPException(404)
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            # neutralise spreadsheet formulas in exported text
            w.writerow({k: ("'" + v if isinstance(v, str) and v[:1] in "=+-@" else v) for k, v in r.items()})
    audit.log(db, b.id, "report.export", "report", None, {"name": name}, user=user)
    db.commit()
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}-{dt.date.today()}.csv"'})


# ------------------------------------------------------------------ industry presets & settings

@router.post("/projects/{pid}/presets")
def presets(pid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    p = owned(db, Project, pid, user)
    n = apply_presets(db, p, user=user)
    db.commit()
    flash(request, f"{n} standard plan(s) added.")
    return RedirectResponse(f"/projects/{pid}", 303)


@router.post("/admin/settings/industry")
def set_industry(request: Request, industry: str = Form(...), stk_on_commitment_due: str = Form(""),
                 user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if industry not in INDUSTRIES:
        raise HTTPException(400, "Unknown industry")
    b = business_of(user, db)
    b.industry, b.stk_on_commitment_due = industry, bool(stk_on_commitment_due)
    audit.log(db, b.id, "settings.industry", "business", b.id, {"industry": industry,
                                                                "stk_on_commitment_due": b.stk_on_commitment_due}, user=user)
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse("/admin/settings", 303)


# ------------------------------------------------------------------ simulator for prompts

@router.post("/simulator/stk/{rid}/{outcome}")
def sim_stk(rid: int, outcome: str, request: Request, user: User = Depends(require("admin")),
            db: Session = Depends(get_db)):
    if settings.mpesa_env == "production":
        raise HTTPException(404)
    pr = db.get(PaymentRequest, rid)
    if not pr or pr.business_id != user.business_id:
        raise HTTPException(404)
    if outcome == "approve":
        body = {"Body": {"stkCallback": {"CheckoutRequestID": pr.checkout_request_id, "ResultCode": 0,
                "ResultDesc": "The service request is processed successfully.", "CallbackMetadata": {"Item": [
                    {"Name": "Amount", "Value": float(pr.amount)},
                    {"Name": "MpesaReceiptNumber", "Value": "SIM" + pr.callback_token[:7].upper()},
                    {"Name": "PhoneNumber", "Value": 254700000000}]}}}}
    else:
        body = {"Body": {"stkCallback": {"CheckoutRequestID": pr.checkout_request_id, "ResultCode": 1032,
                                         "ResultDesc": "Request cancelled by user"}}}
    res = stk.handle_callback(db, pr.callback_token, body)
    flash(request, f"Simulated M-Pesa result: {pr.status}. ({res['ResultDesc']})")
    return RedirectResponse(request.headers.get("referer") or "/simulator", 303)
