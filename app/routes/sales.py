"""Sales, schedules, payments, unmatched queue and statements."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Commitment, Inquiry, Payment, PaymentPlan, Plot, Sale, User
from ..security import new_token
from ..services import accounts, audit, payments, statements
from ..services.automation import replan_reminders
from ..web import business_of, csrf_protect, current_user, flash, render, require
from .core import money, owned

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.post("/inquiries/{iid}/sale")
def sale_create(iid: int, request: Request, plot_id: int = Form(...), plan_id: int = Form(...),
                start_date: str = Form(...), price: str = Form(""), deposit: str = Form(""),
                user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    inq = owned(db, Inquiry, iid, user)
    plot = owned(db, Plot, plot_id, user)
    plan = owned(db, PaymentPlan, plan_id, user)
    if plan.project_id != plot.project_id:
        raise HTTPException(400, "Plan does not belong to the plot's project")
    try:
        sale = accounts.create_sale(db, business_id=user.business_id, customer=inq.customer, plot=plot, plan=plan,
                                    start_date=dt.date.fromisoformat(start_date), price=money(price, "price"),
                                    deposit=money(deposit, "deposit"), inquiry=inq, user=user)
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse(f"/inquiries/{iid}", 303)
    db.commit()
    flash(request, f"Sale created. Account number for M-Pesa: {sale.account_ref}. The inquiry closes automatically "
                   "when the first payment is recorded.")
    return RedirectResponse(f"/sales/{sale.id}", 303)


@router.get("/sales/{sid}")
def sale_view(sid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    commits = db.scalars(select(Commitment).where(Commitment.sale_id == sale.id).order_by(Commitment.due_date.desc())).all()
    return render(request, "sales/view.html", db, sale=sale, s=accounts.summarize(sale), commits=commits)


@router.post("/sales/{sid}/payments")
def manual_payment(sid: int, request: Request, amount: str = Form(...), paid_on: str = Form(...),
                   reference: str = Form(""), source: str = Form("manual"),
                   user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    if source not in ("manual", "bank", "mpesa"):
        raise HTTPException(400, "bad source")
    trans = (reference.strip().upper() or f"MANUAL-{new_token(6).upper()}")
    if db.scalar(select(Payment).where(Payment.trans_id == trans)):
        flash(request, f"A payment with reference {trans} is already recorded.", "err")
        return RedirectResponse(f"/sales/{sid}", 303)
    payments.record_payment(db, business_of(user, db), trans_id=trans, amount=money(amount),
                            bill_ref=sale.account_ref, source=source, sale=sale, user=user,
                            trans_time=dt.datetime.combine(dt.date.fromisoformat(paid_on), dt.time(12)))
    db.commit()
    flash(request, "Payment recorded.")
    return RedirectResponse(f"/sales/{sid}", 303)


@router.post("/sales/{sid}/verify-clearance")
def verify(sid: int, request: Request, user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    r = accounts.verify_clearance(sale)
    accounts.refresh_status(db, sale, actor=user.email)
    audit.log(db, user.business_id, "sale.verify_clearance", "sale", sale.id, {"result": r["result"]}, user=user)
    db.commit()
    flash(request, r["message"], "ok" if r["result"] == "cleared" else "warn")
    return RedirectResponse(f"/sales/{sid}", 303)


@router.post("/sales/{sid}/dispute")
def dispute(sid: int, request: Request, disputed: str = Form(...), note: str = Form(""),
            user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    sale.disputed = disputed == "1"
    audit.log(db, user.business_id, "sale.dispute" if sale.disputed else "sale.dispute_resolved", "sale", sale.id,
              {"note": note}, user=user)
    if not sale.disputed:
        replan_reminders(db, sale)
    db.commit()
    return RedirectResponse(f"/sales/{sid}", 303)


@router.post("/sales/{sid}/cancel")
def cancel(sid: int, request: Request, reason: str = Form(...), user: User = Depends(require("admin")),
           db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    if accounts.total_paid(sale) > 0:
        flash(request, "This sale has payments. Refund or reallocate them before cancelling.", "err")
        return RedirectResponse(f"/sales/{sid}", 303)
    sale.status = "cancelled"
    sale.plot.status = "available"
    accounts.cancel_pending_reminders(db, sale, "sale cancelled")
    audit.log(db, user.business_id, "sale.cancel", "sale", sale.id, {"reason": reason}, user=user)
    db.commit()
    return RedirectResponse(f"/customers/{sale.customer_id}", 303)


@router.post("/sales/{sid}/statement")
def send_statement(sid: int, request: Request, user: User = Depends(require("staff")), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    msg = statements.send_whatsapp_statement(db, business_of(user, db), sale, user=user)
    db.commit()
    if msg is None:
        flash(request, "Customer cannot be messaged (no consent or opted out). Download the PDF instead.", "err")
    else:
        flash(request, f"Statement {msg.status}.", "ok" if msg.status != "failed" else "err")
    return RedirectResponse(f"/sales/{sid}", 303)


@router.get("/sales/{sid}/statement.pdf")
def statement_pdf(sid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sale = owned(db, Sale, sid, user)
    data = statements.pdf(business_of(user, db), sale)
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="statement-{sale.account_ref}.pdf"'})


# ------------------------------------------------------------------ payments

@router.get("/payments")
def payment_list(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Payment).where(Payment.business_id == user.business_id)
                      .order_by(Payment.trans_time.desc()).limit(300)).all()
    return render(request, "payments/list.html", db, rows=rows)


@router.get("/payments/unmatched")
def unmatched(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Payment).where(Payment.business_id == user.business_id, Payment.status == "unmatched")
                      .order_by(Payment.trans_time)).all()
    sales = db.scalars(select(Sale).where(Sale.business_id == user.business_id, Sale.status != "cancelled")).all()
    return render(request, "payments/unmatched.html", db, rows=rows, sales=sales)


@router.post("/payments/{pid}/allocate")
def allocate(pid: int, request: Request, account_ref: str = Form(...), user: User = Depends(require("staff")),
             db: Session = Depends(get_db)):
    p = owned(db, Payment, pid, user)
    sale = payments.find_sale_by_ref(db, user.business_id, account_ref)
    if not sale:
        flash(request, f"No account {account_ref}.", "err")
        return RedirectResponse("/payments/unmatched", 303)
    payments.allocate_unmatched(db, p, sale, user)
    db.commit()
    flash(request, f"KES {p.amount:,.0f} allocated to {sale.account_ref} ({sale.customer.name}).")
    return RedirectResponse("/payments/unmatched", 303)


@router.post("/payments/{pid}/refund")
def refund(pid: int, request: Request, note: str = Form(...), user: User = Depends(require("admin")),
           db: Session = Depends(get_db)):
    """Mark an unmatched or excess payment as refunded outside the system."""
    p = owned(db, Payment, pid, user)
    sale = p.sale
    prev = p.status
    p.status = "refunded"
    audit.log(db, user.business_id, "payment.refund", "payment", p.id, {"was": prev, "note": note}, user=user)
    if sale:
        accounts.refresh_status(db, sale, actor=user.email)
    db.commit()
    return RedirectResponse(f"/sales/{sale.id}" if sale else "/payments/unmatched", 303)
