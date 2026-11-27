"""Callbacks from Safaricom (Daraja C2B) and Meta (WhatsApp Cloud API). No session auth: each is
secured by a secret in the URL / a signed payload, plus an optional IP allow-list for Daraja."""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Business, Message
from ..services import audit, inbox, mpesa, whatsapp

router = APIRouter()
log = logging.getLogger(__name__)


def _daraja_business(token: str, request: Request, db: Session) -> Business:
    if settings.mpesa_allowed_ips:
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (request.client.host if request.client else ""))
        if ip not in settings.mpesa_allowed_ips:
            raise HTTPException(403, "forbidden")
    biz = db.scalar(select(Business).where(Business.callback_token == token))
    if not biz:
        raise HTTPException(404, "unknown")
    return biz


@router.post("/payments-api/c2b/{token}/validation")
async def c2b_validation(token: str, request: Request, db: Session = Depends(get_db)):
    biz = _daraja_business(token, request, db)
    payload = await request.json()
    result = mpesa.validate(db, biz, payload)
    audit.log(db, biz.id, "mpesa.validation", "payment", None,
              {"ref": payload.get("BillRefNumber"), "trans": payload.get("TransID"), "result": result["ResultCode"]},
              actor="mpesa")
    db.commit()
    return JSONResponse(result)


@router.post("/payments-api/c2b/{token}/confirmation")
async def c2b_confirmation(token: str, request: Request, db: Session = Depends(get_db)):
    biz = _daraja_business(token, request, db)
    return JSONResponse(mpesa.confirm(db, biz, await request.json()))


@router.get("/webhooks/whatsapp")
def wa_verify(request: Request):
    p = request.query_params
    if p.get("hub.mode") == "subscribe" and p.get("hub.verify_token") == settings.whatsapp_verify_token:
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(403, "verification failed")


@router.post("/webhooks/whatsapp")
async def wa_receive(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    if not whatsapp.verify_signature(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "bad signature")
    data = json.loads(raw or b"{}")
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            v = change.get("value", {})
            pnid = v.get("metadata", {}).get("phone_number_id")
            biz = db.scalar(select(Business).where(Business.whatsapp_phone_number_id == pnid)) if pnid else None
            if biz is None:
                biz = db.scalar(select(Business).order_by(Business.id)) if settings.whatsapp_phone_number_id == pnid else None
            if biz is None:
                log.warning("WhatsApp webhook for unknown number %s", pnid)
                continue
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in v.get("contacts", [])}
            for m in v.get("messages", []):
                media = m.get(m.get("type"), {}) if m.get("type") in ("image", "document") else {}
                text = (m.get("text", {}).get("body") or m.get("button", {}).get("text")
                        or m.get("interactive", {}).get("button_reply", {}).get("title")
                        or media.get("caption")
                        or f"[{m.get('type')} message]")
                msg, _ = inbox.receive(db, biz, phone=m.get("from"), text=text, external_id=m.get("id"),
                                       profile_name=names.get(m.get("from")))
                if media.get("id") and msg.customer:
                    got = whatsapp.download_media(media["id"])
                    if got:
                        note = inbox.attach_media(db, biz, msg.customer, got[0],
                                                  media.get("filename") or f"whatsapp-{m.get('type')}")
                        msg.body = f"{msg.body} ({note})"
            for s in v.get("statuses", []):
                msg = db.scalar(select(Message).where(Message.external_id == s.get("id")))
                if msg:
                    msg.status = s.get("status", msg.status)
                    if s.get("errors"):
                        msg.error = json.dumps(s["errors"])[:500]
            db.commit()
    return {"ok": True}
