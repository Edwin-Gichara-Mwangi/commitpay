"""Phase 2 screens: hardship cases and evidence, complaints, opt-out reviews, autonomy, SMS webhooks."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import (AIProposal, Business, Complaint, Customer, Evidence, HardshipCase, Message, OptOutReview, User,
                      now)
from ..services import ai, audit, autonomy, cases, inbox, sms
from ..web import business_of, csrf_protect, current_user, flash, render, require
from .core import owned

router = APIRouter(dependencies=[Depends(csrf_protect)])
public = APIRouter()  # no CSRF/session: webhooks


@router.get("/cases")
def case_list(request: Request, tab: str = "hardship", show: str = "open", user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    bid = user.business_id
    if tab == "complaints":
        q = select(Complaint).where(Complaint.business_id == bid)
        if show == "open":
            q = q.where(Complaint.status != "resolved")
        rows = db.scalars(q.order_by(Complaint.created_at.desc())).all()
    elif tab == "optouts":
        q = select(OptOutReview).where(OptOutReview.business_id == bid)
        if show == "open":
            q = q.where(OptOutReview.status == "pending")
        rows = db.scalars(q.order_by(OptOutReview.created_at.desc())).all()
    else:
        tab = "hardship"
        q = select(HardshipCase).where(HardshipCase.business_id == bid)
        if show == "open":
            q = q.where(HardshipCase.status.in_(("open", "evidence_requested", "evidence_received")))
        rows = db.scalars(q.order_by(HardshipCase.created_at.desc())).all()
    return render(request, "cases/list.html", db, rows=rows, tab=tab, show=show,
                  review_on=business_of(user, db).optout_review_enabled)


# ------------------------------------------------------------------ hardship

@router.post("/customers/{cid}/hardship")
def hardship_open(cid: int, request: Request, summary: str = Form(...), user: User = Depends(require("staff")),
                  db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    case = cases.open_case(db, business_of(user, db), c, sale=inbox.primary_sale(c), summary=summary, user=user)
    db.commit()
    return RedirectResponse(f"/hardship/{case.id}", 303)


@router.get("/hardship/{hid}")
def hardship_view(hid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    case = owned(db, HardshipCase, hid, user)
    biz = business_of(user, db)
    link = None
    if case.upload_token and case.token_expires and case.token_expires > now() and case.is_open:
        link = cases.evidence_link(biz, case)
    s = inbox.accounts.summarize(case.sale) if case.sale else None
    return render(request, "cases/hardship.html", db, case=case, link=link, s=s, today=dt.date.today())


@router.post("/hardship/{hid}/request-evidence")
def hardship_request(hid: int, request: Request, user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    case = owned(db, HardshipCase, hid, user)
    if not case.is_open:
        raise HTTPException(400, "Case is closed")
    msg, link = cases.request_evidence(db, business_of(user, db), case, user=user)
    db.commit()
    if msg and msg.status != "failed":
        flash(request, f"Upload link sent by {msg.channel}.")
    else:
        flash(request, f"Could not message the customer ({msg.error if msg else 'no consent or opted out'}). "
                       f"Share this link another way: {link}", "warn")
    return RedirectResponse(f"/hardship/{hid}", 303)


@router.post("/hardship/{hid}/upload")
async def hardship_staff_upload(hid: int, request: Request, file: UploadFile = File(...),
                                user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    case = owned(db, HardshipCase, hid, user)
    data = await file.read()
    try:
        cases.store_evidence(db, case, data, file.filename or "upload", source="staff", user=user)
        db.commit()
        flash(request, "File stored (encrypted).")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/hardship/{hid}", 303)


@router.get("/hardship/{hid}/evidence/{eid}")
def hardship_evidence(hid: int, eid: int, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    case = owned(db, HardshipCase, hid, user)
    ev = owned(db, Evidence, eid, user)
    if ev.case_id != case.id:
        raise HTTPException(404)
    try:
        data = cases.read_evidence(ev)
    except (FileNotFoundError, OSError):
        raise HTTPException(410, "This file has been deleted under the retention policy.")
    audit.log(db, user.business_id, "evidence.view", "evidence", ev.id, user=user)
    db.commit()
    return Response(data, media_type=ev.content_type, headers={
        "Content-Disposition": f'inline; filename="{ev.filename}"', "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"})


@router.post("/hardship/{hid}/decide")
async def hardship_decide(hid: int, request: Request, user: User = Depends(require("admin")),
                          db: Session = Depends(get_db)):
    case = owned(db, HardshipCase, hid, user)
    form = await request.form()
    commitments = []
    for i in range(6):
        a, d = form.get(f"c{i}_amount"), form.get(f"c{i}_date")
        if a and d:
            commitments.append({"amount": str(a).replace(",", ""), "date": d})
    try:
        for r in cases.decide_case(db, case, user, str(form.get("decision")), str(form.get("note") or ""),
                                   str(form.get("arrangement") or ""), commitments):
            flash(request, r)
        db.commit()
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/hardship/{hid}", 303)


@router.get("/evidence/{token}")
def evidence_form(token: str, request: Request, db: Session = Depends(get_db)):
    case = cases.case_for_token(db, token)
    resp = render(request, "cases/evidence_public.html", case=case, token=token,
                  first_name=case.customer.name.split()[0] if case else None,
                  business_name=db.get(Business, case.business_id).name if case else None,
                  max_mb=cases.settings.evidence_max_mb)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@router.post("/evidence/{token}")
async def evidence_upload(token: str, request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    case = cases.case_for_token(db, token)
    if not case:
        raise HTTPException(404, "This link has expired or is not valid.")
    data = await file.read(cases.settings.evidence_max_mb * 1024 * 1024 + 1)
    try:
        cases.store_evidence(db, case, data, file.filename or "upload", source="customer_link")
        db.commit()
        flash(request, "Thank you. Your document was received securely.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/evidence/{token}", 303)


# ------------------------------------------------------------------ complaints

@router.post("/customers/{cid}/complaints")
def complaint_open(cid: int, request: Request, summary: str = Form(...), user: User = Depends(require("staff")),
                   db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    comp = cases.open_complaint(db, business_of(user, db), c, summary, sale=inbox.primary_sale(c), user=user)
    db.commit()
    return RedirectResponse(f"/complaints/{comp.id}", 303)


@router.get("/complaints/{cid}")
def complaint_view(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    comp = owned(db, Complaint, cid, user)
    staff = db.scalars(select(User).where(User.business_id == user.business_id, User.active.is_(True),
                                          User.role != "viewer")).all()
    return render(request, "cases/complaint.html", db, comp=comp, staff=staff)


@router.post("/complaints/{cid}")
def complaint_update(cid: int, request: Request, status: str = Form(...), assigned_to: str = Form(""),
                     resolution: str = Form(""), user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    comp = owned(db, Complaint, cid, user)
    assignee = owned(db, User, int(assigned_to), user).id if assigned_to else None
    try:
        cases.update_complaint(db, comp, user, status=status, assigned_to=assignee, resolution=resolution.strip())
        db.commit()
        flash(request, "Saved.")
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/complaints/{cid}", 303)


# ------------------------------------------------------------------ opt-out review

@router.get("/optout-reviews/{rid}")
def optout_view(rid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    r = owned(db, OptOutReview, rid, user)
    msgs = db.scalars(select(Message).where(Message.customer_id == r.customer_id).order_by(Message.at.desc()).limit(10)).all()
    return render(request, "cases/optout.html", db, r=r, msgs=msgs)


@router.post("/optout-reviews/{rid}")
def optout_decide(rid: int, request: Request, decision: str = Form(...), basis: str = Form(""),
                  user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    r = owned(db, OptOutReview, rid, user)
    try:
        flash(request, cases.decide_optout(db, r, user, decision, basis))
        db.commit()
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/optout-reviews/{rid}", 303)


# ------------------------------------------------------------------ autonomy

@router.get("/admin/autonomy")
def autonomy_view(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    biz = business_of(user, db)
    engine = ai.get_engine().name
    rows = autonomy.overview(db, biz, engine)
    db.commit()
    recent = db.scalars(select(AIProposal).where(AIProposal.business_id == biz.id,
                                                 AIProposal.status.in_(("auto_applied", "auto_confirmed"))
                                                 | AIProposal.auto_reverted.is_(True))
                        .order_by(AIProposal.created_at.desc()).limit(30)).all()
    from ..services.billing import plan_of
    return render(request, "admin/autonomy.html", db, rows=rows, engine=engine, recent=recent, cats=ai.CATEGORIES,
                  plan_ok=plan_of(biz).autonomy)


@router.post("/admin/autonomy/{category}")
def autonomy_save(category: str, request: Request, enabled: str = Form(""), min_confidence: float = Form(...),
                  min_precision: float = Form(...), min_samples: int = Form(...), holdout_pct: float = Form(...),
                  user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if category not in autonomy.ELIGIBLE:
        raise HTTPException(400, "This category cannot be automated")
    if not (0.5 <= min_confidence <= 1 and 0.5 <= min_precision <= 1 and 10 <= min_samples <= 10000
            and 0.0 <= holdout_pct <= 0.5):
        raise HTTPException(400, "Out of range: confidence/precision 50-100%, samples >= 10, hold-out 0-50%")
    r = autonomy.get_rule(db, user.business_id, category)
    before = {"enabled": r.enabled, "min_precision": r.min_precision}
    r.enabled, r.min_confidence, r.min_precision = bool(enabled), min_confidence, min_precision
    r.min_samples, r.holdout_pct, r.updated_by = min_samples, holdout_pct, user.id
    audit.log(db, user.business_id, "autonomy.update", "autonomy_rule", r.id,
              {"category": category, "before": before, "enabled": r.enabled, "min_precision": min_precision,
               "min_samples": min_samples}, user=user)
    db.commit()
    flash(request, f"Autonomy for {category.replace('_', ' ')} {'ON' if r.enabled else 'off'}.")
    return RedirectResponse("/admin/autonomy", 303)


@router.post("/inbox/{pid}/review-auto")
def review_auto(pid: int, request: Request, verdict: str = Form(...), user: User = Depends(require("staff")),
                db: Session = Depends(get_db)):
    p = owned(db, AIProposal, pid, user)
    try:
        for r in inbox.review_auto(db, p, user, correct=verdict == "correct"):
            flash(request, r)
        db.commit()
    except ValueError as e:
        flash(request, str(e), "err")
    return RedirectResponse(f"/inbox/{pid}", 303)


# ------------------------------------------------------------------ SMS webhooks (Africa's Talking)

def _sms_business(db: Session, token: str) -> Business:
    biz = db.scalar(select(Business).where(Business.callback_token == token))
    if not biz:
        raise HTTPException(404, "unknown")
    return biz


@public.post("/webhooks/sms/{token}")
async def sms_inbound(token: str, request: Request, db: Session = Depends(get_db)):
    biz = _sms_business(db, token)
    f = await request.form()
    text, phone = str(f.get("text") or "").strip(), str(f.get("from") or "")
    if text and phone:
        inbox.receive(db, biz, phone=phone, text=text, external_id=f"sms-{f.get('id')}" if f.get("id") else None,
                      channel="sms")
        db.commit()
    return PlainTextResponse("OK")


@public.post("/webhooks/sms/{token}/delivery")
async def sms_delivery(token: str, request: Request, db: Session = Depends(get_db)):
    biz = _sms_business(db, token)
    f = await request.form()
    msg = db.scalar(select(Message).where(Message.business_id == biz.id, Message.channel == "sms",
                                          Message.external_id == str(f.get("id") or "")))
    if msg:
        msg.status = sms.DELIVERY_STATUS.get(str(f.get("status")), msg.status)
        if msg.status == "failed":
            msg.error = str(f.get("failureReason") or "delivery failed")[:300]
        db.commit()
    return PlainTextResponse("OK")
