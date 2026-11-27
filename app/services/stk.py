"""Payment prompts sent to customers' phones: M-Pesa STK push (Lipa na M-Pesa Online) and payment links.

* Staff can send a prompt from an account; the customer just enters their M-Pesa PIN.
* A payment link is a private page the buyer (or a relative paying on their behalf, common for buyers abroad)
  opens to request a prompt on any Safaricom number.
* Optionally, a prompt is sent on the day a customer promised to pay.

The callback posts the payment through the same ``payments.record_payment`` path as Paybill payments,
idempotent on the M-Pesa receipt number, so a payment can never be counted twice even if the C2B confirmation
also arrives. Without Daraja credentials and a passkey, prompts are *simulated* and can be completed from the
Simulator.
"""
from __future__ import annotations

import base64
import datetime as dt
import re
from decimal import Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import security
from ..config import settings
from ..models import Business, Invoice, PaymentLink, PaymentRequest, Sale, now
from . import accounts, audit, payments
from .notify import notify

SAFARICOM_RE = re.compile(r"^254(7\d{8}|1\d{8})$")
MAX_PENDING_PER_LINK = 3


def is_mpesa_number(phone: str | None) -> bool:
    return bool(phone and SAFARICOM_RE.match(phone))


def _timestamp() -> str:
    return (now() + dt.timedelta(hours=3)).strftime("%Y%m%d%H%M%S")  # EAT


def _push(shortcode: str, passkey: str, amount: int, phone: str, account_ref: str, desc: str,
          callback_url: str) -> dict:
    """Call Daraja. Returns {'ok': bool, 'checkout_request_id': ..., 'error': ...}."""
    if not (settings.mpesa_consumer_key and passkey and shortcode):
        return {"ok": True, "checkout_request_id": "SIM-" + security.new_token(8), "simulated": True}
    from .mpesa import DarajaClient
    ts = _timestamp()
    body = {"BusinessShortCode": shortcode,
            "Password": base64.b64encode(f"{shortcode}{passkey}{ts}".encode()).decode(),
            "Timestamp": ts, "TransactionType": "CustomerPayBillOnline", "Amount": amount,
            "PartyA": phone, "PartyB": shortcode, "PhoneNumber": phone, "CallBackURL": callback_url,
            "AccountReference": account_ref[:12], "TransactionDesc": desc[:13]}
    try:
        client = DarajaClient()
        r = httpx.post(f"{client.base}/mpesa/stkpush/v1/processrequest", json=body,
                       headers={"Authorization": f"Bearer {client.token()}"}, timeout=30)
        data = r.json()
        if r.status_code >= 400 or str(data.get("ResponseCode")) != "0":
            return {"ok": False, "error": data.get("errorMessage") or data.get("ResponseDescription") or r.text[:200]}
        return {"ok": True, "checkout_request_id": data.get("CheckoutRequestID")}
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return {"ok": False, "error": str(e)[:200]}


def _callback_url(token: str) -> str:
    return f"{settings.public_base_url.rstrip('/')}/payments-api/stk/{token}"


def request_payment(db: Session, business: Business, sale: Sale, amount, phone: str, *, source="staff",
                    user=None, link: PaymentLink | None = None, commitment_id: int | None = None) -> PaymentRequest:
    p = security.normalize_phone(phone)
    amt = accounts.q(amount)
    if not is_mpesa_number(p):
        raise ValueError("M-Pesa prompts only reach Kenyan Safaricom numbers (07.. or 01..). "
                         "Customers abroad can pay through the Paybill or ask someone in Kenya to use the payment link.")
    if amt < 1 or amt != amt.to_integral_value():
        raise ValueError("Enter a whole amount of at least KES 1.")
    if amt > 250000:
        raise ValueError("M-Pesa allows at most KES 250,000 per transaction; split the payment.")
    if sale.status not in ("active",):
        raise ValueError(f"This account is {sale.status}; no payment is due.")
    if link is not None:
        pending = db.scalar(select(func.count(PaymentRequest.id)).where(
            PaymentRequest.link_id == link.id, PaymentRequest.status == "pending",
            PaymentRequest.created_at >= now() - dt.timedelta(minutes=10))) or 0
        if pending >= MAX_PENDING_PER_LINK:
            raise ValueError("Several prompts are already waiting. Check the phone, or try again in a few minutes.")
    token = security.new_token(24)
    pr = PaymentRequest(business_id=business.id, purpose="sale", sale=sale, amount=amt,
                        phone_masked=security.mask_phone(p), account_ref=sale.account_ref, callback_token=token,
                        source=source, created_by=getattr(user, "id", None), link_id=link.id if link else None,
                        commitment_id=commitment_id)
    res = _push(business.paybill or "", settings.mpesa_passkey, int(amt), p, sale.account_ref,
                "Instalment", _callback_url(token))
    if res["ok"]:
        pr.checkout_request_id = res["checkout_request_id"]
    else:
        pr.status, pr.result_desc = "failed", res["error"]
    db.add(pr)
    db.flush()
    audit.log(db, business.id, "stk.request", "payment_request", pr.id,
              {"sale": sale.account_ref, "amount": amt, "source": source, "ok": res["ok"]},
              user=user, actor=None if user else source)
    return pr


def request_invoice_payment(db: Session, invoice: Invoice, phone: str, user) -> PaymentRequest:
    """Subscription invoice paid by prompt to the platform's own Paybill."""
    p = security.normalize_phone(phone)
    if not is_mpesa_number(p):
        raise ValueError("Enter a Safaricom M-Pesa number.")
    token = security.new_token(24)
    pr = PaymentRequest(business_id=invoice.business_id, purpose="subscription", invoice_id=invoice.id,
                        amount=accounts.q(invoice.total), phone_masked=security.mask_phone(p),
                        account_ref=invoice.number, callback_token=token, source="billing", created_by=user.id)
    res = _push(settings.platform_paybill, settings.platform_passkey, int(accounts.q(invoice.total)), p,
                invoice.number, "Subscription", _callback_url(token))
    if res["ok"]:
        pr.checkout_request_id = res["checkout_request_id"]
    else:
        pr.status, pr.result_desc = "failed", res["error"]
    db.add(pr)
    db.flush()
    return pr


def handle_callback(db: Session, token: str, body: dict) -> dict:
    pr = db.scalar(select(PaymentRequest).where(PaymentRequest.callback_token == token))
    if not pr:
        return {"ResultCode": 1, "ResultDesc": "Unknown request"}
    cb = (body.get("Body") or {}).get("stkCallback") or {}
    if pr.checkout_request_id and cb.get("CheckoutRequestID") and cb["CheckoutRequestID"] != pr.checkout_request_id:
        return {"ResultCode": 1, "ResultDesc": "Mismatched request"}
    if pr.status != "pending":
        return {"ResultCode": 0, "ResultDesc": "Already processed"}
    code = int(cb.get("ResultCode", -1))
    pr.result_desc = str(cb.get("ResultDesc", ""))[:300]
    pr.completed_at = now()
    if code != 0:
        pr.status = "cancelled" if code == 1032 else ("no_response" if code == 1037 else "failed")
        audit.log(db, pr.business_id, "stk.result", "payment_request", pr.id, {"code": code}, actor="mpesa")
        db.commit()
        return {"ResultCode": 0, "ResultDesc": "Accepted"}
    meta = {i.get("Name"): i.get("Value") for i in (cb.get("CallbackMetadata") or {}).get("Item", [])}
    receipt = str(meta.get("MpesaReceiptNumber") or "").strip()
    amount = Decimal(str(meta.get("Amount") or pr.amount))
    if not receipt:
        pr.status = "failed"
        db.commit()
        return {"ResultCode": 0, "ResultDesc": "Accepted"}
    pr.status, pr.mpesa_receipt = "paid", receipt
    business = db.get(Business, pr.business_id)
    if pr.purpose == "sale" and pr.sale:
        payments.record_payment(db, business, trans_id=receipt, amount=amount, bill_ref=pr.account_ref, sale=pr.sale,
                                source="mpesa_stk", raw=body,
                                msisdn_masked=security.mask_phone(str(meta.get("PhoneNumber") or "")) or None)
    elif pr.purpose == "subscription":
        inv = db.get(Invoice, pr.invoice_id)
        if inv and inv.status == "open":
            inv.status, inv.paid_at, inv.paid_ref = "paid", now(), receipt
            notify(db, business.id, "invoice_paid", f"Subscription invoice {inv.number} paid ({receipt}).", priority=3,
                   link="/billing")
    audit.log(db, pr.business_id, "stk.paid", "payment_request", pr.id, {"receipt": receipt, "amount": amount},
              actor="mpesa")
    db.commit()
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


def expire_stale(db: Session) -> int:
    n = 0
    for pr in db.scalars(select(PaymentRequest).where(PaymentRequest.status == "pending",
                                                      PaymentRequest.created_at < now() - dt.timedelta(minutes=15))):
        pr.status, pr.result_desc = "no_response", "no result from M-Pesa within 15 minutes"
        n += 1
    return n


# ------------------------------------------------------------------ payment links

def get_or_create_link(db: Session, sale: Sale, user=None, days: int = 30) -> PaymentLink:
    link = db.scalar(select(PaymentLink).where(PaymentLink.sale_id == sale.id, PaymentLink.expires_at > now())
                     .order_by(PaymentLink.expires_at.desc()))
    if link and link.expires_at > now() + dt.timedelta(days=3):
        return link
    link = PaymentLink(business_id=sale.business_id, sale=sale, token=security.new_token(24),
                       expires_at=now() + dt.timedelta(days=days), created_by=getattr(user, "id", None))
    db.add(link)
    db.flush()
    return link


def link_url(link: PaymentLink) -> str:
    return f"{settings.public_base_url.rstrip('/')}/pay/{link.token}"


def link_for_token(db: Session, token: str) -> PaymentLink | None:
    if not token or len(token) < 20:
        return None
    link = db.scalar(select(PaymentLink).where(PaymentLink.token == token))
    return link if link and link.expires_at > now() else None


def suggested_amount(sale: Sale) -> Decimal:
    s = accounts.summarize(sale)
    if s.arrears > 0:
        return s.arrears
    if s.next_due:
        return s.next_due.outstanding
    return s.balance
