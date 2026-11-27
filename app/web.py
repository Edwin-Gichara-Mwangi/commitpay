"""Shared web helpers: templates, auth dependencies, CSRF, flash messages."""
from __future__ import annotations

import datetime as dt
import secrets
from decimal import Decimal
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from .db import get_db
from .models import Business, Notification, User
from .security import has_role

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def kes(v, decimals=0):
    if v is None or v == "":
        return "-"
    return f"KES {Decimal(v):,.{decimals}f}"


def fdate(v, fmt="%d %b %Y"):
    return v.strftime(fmt) if v else "-"


def fdt(v):
    return v.strftime("%d %b %Y %H:%M") if v else "-"


templates.env.filters.update(kes=kes, fdate=fdate, fdt=fdt)
templates.env.globals["now"] = dt.datetime.utcnow


class LoginRequired(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if not user or not user.active:
        raise LoginRequired()
    request.state.user = user
    return user


def require(role: str):
    def dep(user: User = Depends(current_user)) -> User:
        if not has_role(user.role, role):
            raise HTTPException(403, f"This action needs the '{role}' role or higher.")
        return user
    return dep


def is_platform_admin(user: User) -> bool:
    from .config import settings
    return bool(user.is_platform_admin or user.email.lower() in settings.platform_admin_emails)


def require_platform(user: User = Depends(current_user)) -> User:
    if not is_platform_admin(user):
        raise HTTPException(403, "Platform administrators only")
    return user


templates.env.globals["is_platform_admin"] = is_platform_admin


def business_of(user: User, db: Session) -> Business:
    return db.get(Business, user.business_id)


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(24)
    return tok


async def csrf_protect(request: Request):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        form = await request.form()
        sent = form.get("csrf") or request.headers.get("x-csrf-token")
        if not sent or not secrets.compare_digest(str(sent), request.session.get("csrf", "")):
            raise HTTPException(400, "Invalid or missing form token. Reload the page and try again.")


def flash(request: Request, text: str, kind: str = "ok"):
    request.session.setdefault("flash", []).append([kind, text])


def render(request: Request, name: str, db: Session | None = None, **ctx):
    user = getattr(request.state, "user", None)
    if user is not None and db is not None:
        ctx.setdefault("unread_p1", db.query(Notification).filter(
            Notification.business_id == user.business_id, Notification.read.is_(False),
            Notification.priority == 1).count())
        ctx.setdefault("business", db.get(Business, user.business_id))
    from .services.industries import vocab
    ctx.setdefault("T", vocab(ctx.get("business")))
    flashes = request.session.pop("flash", [])
    return templates.TemplateResponse(request, name, {"user": user, "flashes": flashes,
                                                      "csrf": csrf_token(request), **ctx})
