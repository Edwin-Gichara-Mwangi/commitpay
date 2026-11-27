import datetime as dt
import re

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Business, User, now
from ..security import hash_password, verify_password
from ..services import audit
from ..web import csrf_protect, flash, render

router = APIRouter(dependencies=[Depends(csrf_protect)])


@router.get("/login")
def login_form(request: Request, db: Session = Depends(get_db), next: str = "/"):
    if not db.scalar(select(func.count(User.id))):
        return RedirectResponse("/setup", 303)
    return render(request, "login.html", next=next)


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/"),
          db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user and user.locked_until and user.locked_until > now():
        flash(request, "Account temporarily locked after repeated failed logins. Try again later.", "err")
        return RedirectResponse("/login", 303)
    if not user or not user.active or not verify_password(password, user.password_hash):
        if user:
            user.failed_logins += 1
            if user.failed_logins >= 5:
                user.locked_until = now() + dt.timedelta(minutes=15)
                user.failed_logins = 0
            audit.log(db, user.business_id, "auth.failed", "user", user.id, actor=user.email)
            db.commit()
        flash(request, "Wrong email or password.", "err")
        return RedirectResponse("/login", 303)
    user.failed_logins, user.locked_until = 0, None
    request.session.clear()
    request.session["uid"] = user.id
    audit.log(db, user.business_id, "auth.login", "user", user.id, user=user)
    db.commit()
    return RedirectResponse(next if next.startswith("/") and not next.startswith("//") else "/", 303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)


@router.get("/setup")
def setup_form(request: Request, db: Session = Depends(get_db)):
    if db.scalar(select(func.count(User.id))):
        return RedirectResponse("/login", 303)
    return render(request, "setup.html")


@router.post("/setup")
def setup(request: Request, business_name: str = Form(...), paybill: str = Form(""), name: str = Form(...),
          email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    if db.scalar(select(func.count(User.id))):
        return RedirectResponse("/login", 303)
    if len(password) < 10:
        flash(request, "Use a password of at least 10 characters.", "err")
        return RedirectResponse("/setup", 303)
    slug = re.sub(r"[^a-z0-9]+", "-", business_name.lower()).strip("-")[:50] or "business"
    b = Business(name=business_name.strip(), slug=slug, paybill=paybill.strip() or None)
    from ..services.billing import start_trial
    start_trial(b)
    db.add(b)
    db.flush()
    u = User(business_id=b.id, email=email.strip().lower(), name=name.strip(), password_hash=hash_password(password),
             role="owner")
    db.add(u)
    db.flush()
    audit.log(db, b.id, "business.create", "business", b.id, user=u)
    db.commit()
    request.session["uid"] = u.id
    flash(request, "Business created. Next: add a project with plots and payment plans.")
    return RedirectResponse("/projects", 303)
