"""M-Pesa Daraja Customer-to-Business (C2B) integration.

* ``validate`` answers Safaricom's validation request: unknown account references are rejected
  *before* the payment is accepted (needs External Validation enabled on the Paybill by Safaricom).
* ``confirm`` handles the confirmation callback: posts the payment to the matching account, or
  places it in the unmatched-payments queue.
* ``DarajaClient`` gets OAuth tokens and registers the callback URLs.

Note: Daraja refuses callback URLs that contain words such as "mpesa" or "safaricom", so the routes
live under ``/payments-api/c2b/<token>/...``.
"""
from __future__ import annotations

import base64
import datetime as dt
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Business
from . import payments

ACCEPT = {"ResultCode": "0", "ResultDesc": "Accepted"}
REJECT_ACCOUNT = {"ResultCode": "C2B00012", "ResultDesc": "Rejected: invalid account number"}
REJECT_AMOUNT = {"ResultCode": "C2B00013", "ResultDesc": "Rejected: invalid amount"}
REJECT_SHORTCODE = {"ResultCode": "C2B00015", "ResultDesc": "Rejected: invalid shortcode"}


def parse_trans_time(s: str | None) -> dt.datetime:
    try:
        # Daraja sends EAT (UTC+3) as YYYYMMDDHHMMSS; store as naive UTC
        return dt.datetime.strptime(str(s), "%Y%m%d%H%M%S") - dt.timedelta(hours=3)
    except (TypeError, ValueError):
        return dt.datetime.utcnow()


def _amount(payload: dict) -> Decimal | None:
    try:
        a = Decimal(str(payload.get("TransAmount", "")).replace(",", ""))
        return a if a > 0 else None
    except InvalidOperation:
        return None


def _business_for(db: Session, business: Business | None, payload: dict) -> Business | None:
    if business:
        sc = str(payload.get("BusinessShortCode") or "")
        if business.paybill and sc and sc != business.paybill:
            return None
        return business
    return db.scalar(select(Business).where(Business.paybill == str(payload.get("BusinessShortCode"))))


def validate(db: Session, business: Business | None, payload: dict) -> dict:
    biz = _business_for(db, business, payload)
    if not biz:
        return REJECT_SHORTCODE
    if _amount(payload) is None:
        return REJECT_AMOUNT
    if not payments.find_sale_by_ref(db, biz.id, payload.get("BillRefNumber")):
        return REJECT_ACCOUNT
    return ACCEPT


def confirm(db: Session, business: Business | None, payload: dict) -> dict:
    biz = _business_for(db, business, payload)
    if not biz:
        # Still acknowledge; Safaricom has already moved the money. Log for investigation.
        return {"ResultCode": "0", "ResultDesc": "Received (unknown shortcode)"}
    amount = _amount(payload)
    trans_id = str(payload.get("TransID") or "").strip()
    if not trans_id or amount is None:
        return {"ResultCode": "0", "ResultDesc": "Received (ignored: missing data)"}
    name = " ".join(x for x in (payload.get("FirstName"), payload.get("MiddleName"), payload.get("LastName")) if x)
    payments.record_payment(db, biz, trans_id=trans_id, amount=amount, bill_ref=payload.get("BillRefNumber"),
                            trans_time=parse_trans_time(payload.get("TransTime")),
                            msisdn_masked=str(payload.get("MSISDN") or "") or None, payer_name=name or None,
                            source="mpesa", raw=payload)
    db.commit()
    return ACCEPT


class DarajaClient:
    def __init__(self, consumer_key=None, consumer_secret=None, base_url=None):
        self.key = consumer_key or settings.mpesa_consumer_key
        self.secret = consumer_secret or settings.mpesa_consumer_secret
        self.base = base_url or settings.mpesa_base_url

    def token(self) -> str:
        auth = base64.b64encode(f"{self.key}:{self.secret}".encode()).decode()
        r = httpx.get(f"{self.base}/oauth/v1/generate", params={"grant_type": "client_credentials"},
                      headers={"Authorization": f"Basic {auth}"}, timeout=30)
        r.raise_for_status()
        return r.json()["access_token"]

    def register_urls(self, business: Business, public_base_url: str | None = None) -> dict:
        base = (public_base_url or settings.public_base_url).rstrip("/")
        body = {
            "ShortCode": business.paybill,
            "ResponseType": "Cancelled",  # if our validation URL is unreachable, Safaricom cancels the payment
            "ConfirmationURL": f"{base}/payments-api/c2b/{business.callback_token}/confirmation",
            "ValidationURL": f"{base}/payments-api/c2b/{business.callback_token}/validation",
        }
        r = httpx.post(f"{self.base}/mpesa/c2b/v2/registerurl", json=body,
                       headers={"Authorization": f"Bearer {self.token()}"}, timeout=30)
        r.raise_for_status()
        return r.json()

    def simulate(self, business: Business, amount: int, bill_ref: str, msisdn: str = "254708374149") -> dict:
        """Sandbox only: ask Daraja to simulate a customer paying the Paybill."""
        body = {"ShortCode": business.paybill, "CommandID": "CustomerPayBillOnline", "Amount": amount,
                "Msisdn": msisdn, "BillRefNumber": bill_ref}
        r = httpx.post(f"{self.base}/mpesa/c2b/v2/simulate", json=body,
                       headers={"Authorization": f"Bearer {self.token()}"}, timeout=30)
        r.raise_for_status()
        return r.json()
