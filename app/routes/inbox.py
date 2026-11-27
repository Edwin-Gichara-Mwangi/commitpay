"""Shared inbox: AI proposals awaiting a decision and WhatsApp conversations."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AIProposal, Customer, Message, User
from ..services import ai, inbox as svc, whatsapp
from ..services.statements import statement_params
from ..web import business_of, csrf_protect, current_user, flash, render, require
from .core import owned

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/inbox")
def inbox(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    pending = db.scalars(select(AIProposal).where(AIProposal.business_id == user.business_id,
                                                  AIProposal.status == "pending").order_by(AIProposal.created_at)).all()
    last = (select(Message.customer_id, func.max(Message.at).label("at"))
            .where(Message.business_id == user.business_id).group_by(Message.customer_id).subquery())
    threads = db.execute(select(Customer, last.c.at).join(last, last.c.customer_id == Customer.id)
                         .order_by(last.c.at.desc()).limit(50)).all()
    auto = db.scalars(select(AIProposal).where(AIProposal.business_id == user.business_id,
                                               AIProposal.status == "auto_applied").order_by(AIProposal.created_at)).all()
    return render(request, "inbox/list.html", db, pending=pending, threads=threads, cats=ai.CATEGORIES, auto=auto)


@router.get("/inbox/{pid}")
def proposal_view(pid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = owned(db, AIProposal, pid, user)
    ctx = svc.build_context(p.customer, svc.business_today(business_of(user, db)))
    return render(request, "inbox/proposal.html", db, p=p, cats=ai.CATEGORIES, ctx=ctx,
                  sale=svc.primary_sale(p.customer))


@router.post("/inbox/{pid}/decide")
async def proposal_decide(pid: int, request: Request, user: User = Depends(require("staff")),
                          db: Session = Depends(get_db)):
    p = owned(db, AIProposal, pid, user)
    form = await request.form()
    action = form.get("action")
    if action not in ("confirm", "correct", "dismiss"):
        raise HTTPException(400, "bad action")
    commitments = []
    for i in range(4):
        amt, day = form.get(f"c{i}_amount"), form.get(f"c{i}_date")
        if amt or day:
            commitments.append({"amount": float(str(amt).replace(",", "")) if amt else None, "date": day or None,
                                "text": "entered by staff"})
    try:
        results = svc.decide(db, p, user, action=action, category=form.get("category") or None,
                             commitments=commitments, note=form.get("note") or None)
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse(f"/inbox/{pid}", 303)
    db.commit()
    for r in results:
        flash(request, r)
    nxt = db.scalar(select(AIProposal.id).where(AIProposal.business_id == user.business_id,
                                                AIProposal.status == "pending").order_by(AIProposal.created_at))
    return RedirectResponse(f"/inbox/{nxt}" if nxt else "/inbox", 303)


@router.get("/conversations/{cid}")
def conversation(cid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    msgs = db.scalars(select(Message).where(Message.customer_id == c.id).order_by(Message.at)).all()
    return render(request, "inbox/conversation.html", db, c=c, msgs=msgs, window=whatsapp.service_window_open(c),
                  sale=svc.primary_sale(c))


@router.post("/conversations/{cid}/reply")
def reply(cid: int, request: Request, text: str = Form(...), channel: str = Form("auto"),
          user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    if channel not in ("auto", "sms"):
        raise HTTPException(400, "bad channel")
    msg = whatsapp.send_text(db, business_of(user, db), c, text.strip(), user=user, channel=channel)
    db.commit()
    if msg.status == "failed":
        flash(request, f"Not sent: {msg.error}", "err")
    return RedirectResponse(f"/conversations/{cid}", 303)


@router.post("/conversations/{cid}/statement")
def send_statement_template(cid: int, request: Request, user: User = Depends(require("staff")),
                            db: Session = Depends(get_db)):
    c = owned(db, Customer, cid, user)
    sale = svc.primary_sale(c) or (c.sales[-1] if c.sales else None)
    if not sale:
        flash(request, "No account to send a statement for.", "err")
        return RedirectResponse(f"/conversations/{cid}", 303)
    biz = business_of(user, db)
    if not c.can_message:
        flash(request, "Customer has no consent or has opted out.", "err")
        return RedirectResponse(f"/conversations/{cid}", 303)
    whatsapp.send_template(db, biz, c, "account_statement", statement_params(biz, sale), user=user, enforce_policy=False)
    db.commit()
    return RedirectResponse(f"/conversations/{cid}", 303)
