"""Customer messaging: WhatsApp Business Platform (Cloud API) first, SMS as the fallback channel.

Outgoing automated messages use pre-approved templates. Free-form WhatsApp text is only allowed inside the
24-hour customer-service window that opens when the customer messages us. Every automated send goes
through ``policy_check`` (consent, stop requests, opt-out review scope, hardship holds, paused sequences,
quiet hours, frequency caps). With no WHATSAPP_TOKEN / AT_API_KEY configured, messages are recorded as
``simulated`` so the system can be run end to end without provider accounts.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Business, Customer, Message, now
from . import sms

# name -> (pricing category, body with {{n}} placeholders). Submit these exact bodies to Meta for approval.
TEMPLATES: dict[str, tuple[str, str]] = {
    "payment_reminder_upcoming": ("utility",
        "Hello {{1}}, a reminder that your payment of KES {{2}} for {{3}} is due on {{4}}. "
        "Pay via M-Pesa Paybill {{5}}, account number {{6}}. Outstanding balance: KES {{7}}."),
    "payment_due_today": ("utility",
        "Hello {{1}}, your payment of KES {{2}} for {{3}} is due today. "
        "Pay via M-Pesa Paybill {{4}}, account number {{5}}. Reply here if you need to talk to us."),
    "payment_overdue": ("utility",
        "Hello {{1}}, your payment for {{2}} due on {{3}} has not been received. Amount in arrears: KES {{4}}. "
        "Pay via M-Pesa Paybill {{5}}, account number {{6}}, or reply to let us know when you will pay."),
    "commitment_due": ("utility",
        "Hello {{1}}, as you indicated, a payment of KES {{2}} for {{3}} is expected on {{4}}. "
        "Paybill {{5}}, account number {{6}}. Thank you."),
    "payment_received": ("utility",
        "Hello {{1}}, we have received KES {{2}} for {{3}} (ref {{4}}). Total paid: KES {{5}}. Balance: KES {{6}}."),
    "account_statement": ("utility",
        "Hello {{1}}, statement for {{2}} (account {{3}}): Price KES {{4}}, Paid KES {{5}}, "
        "Balance KES {{6}}. Next payment: {{7}}."),
    "hardship_evidence_request": ("utility",
        "Hello {{1}}, we are sorry to hear about your situation. If you would like us to consider it, you can "
        "upload supporting documents securely here: {{2}} (link valid for {{3}} days). This is optional."),
    "payment_link": ("utility",
        "Hello {{1}}, you can pay for {{2}} securely here: {{3}} (amount due KES {{4}}). You can also pay via "
        "M-Pesa Paybill {{5}}, account number {{6}}."),
    "inquiry_followup": ("marketing",
        "Hello {{1}}, thank you for your interest in {{2}}. Would you like to reserve a plot or book a site visit? "
        "Reply YES to proceed or STOP to opt out."),
}

# Messages a customer under an "essential only" opt-out decision may still receive (they report what the
# customer did; they do not chase payment). Only used when the opt-out review workflow is switched on.
ESSENTIAL_TEMPLATES = {"payment_received", "account_statement"}
# Messages that answer something the customer did, so they are not counted against frequency caps.
TRANSACTIONAL = {"payment_received", "account_statement", "hardship_evidence_request", "payment_link"}
RETRY_LATER = ("quiet hours", "before customer's preferred hour", "daily message limit reached",
               "weekly message limit reached", "paused: customer reply awaiting review")


def render(template: str, params: list) -> str:
    body = TEMPLATES[template][1]
    for i, p in enumerate(params, start=1):
        body = body.replace("{{%d}}" % i, str(p))
    return body


def local_now(customer: Customer, at: dt.datetime | None = None) -> dt.datetime:
    at = at or now()
    try:
        tz = ZoneInfo(customer.timezone or "Africa/Nairobi")
    except Exception:
        tz = ZoneInfo("Africa/Nairobi")
    return at.replace(tzinfo=dt.timezone.utc).astimezone(tz)


def in_quiet_hours(business: Business, customer: Customer, at: dt.datetime | None = None) -> bool:
    h = local_now(customer, at).hour
    s, e = business.quiet_start, business.quiet_end
    return (h >= s or h < e) if s > e else (s <= h < e)


def service_window_open(customer: Customer, at: dt.datetime | None = None) -> bool:
    return bool(customer.last_inbound_at and (at or now()) - customer.last_inbound_at < dt.timedelta(hours=24))


def automated_count(db: Session, customer: Customer, since: dt.datetime) -> int:
    return db.scalar(select(func.count(Message.id)).where(
        Message.customer_id == customer.id, Message.direction == "out", Message.sent_by.is_(None),
        Message.template.is_not(None), Message.template.not_in(TRANSACTIONAL), Message.fallback_of_id.is_(None),
        Message.status != "failed", Message.at >= since)) or 0


def policy_check(db: Session, business: Business, customer: Customer, at: dt.datetime | None = None,
                 template: str | None = None) -> str | None:
    """Return None if an automated message may be sent now, otherwise the reason it may not."""
    at = at or now()
    transactional = template in TRANSACTIONAL
    if customer.deleted:
        return "customer deleted"
    if not customer.phone:
        return "no phone number"
    if not customer.consent_given and not (customer.automation_halted and customer.messaging_scope == "essential"):
        return "no consent recorded"
    if customer.automation_halted:
        if not (business.optout_review_enabled and customer.messaging_scope == "essential"
                and template in ESSENTIAL_TEMPLATES):
            return "automated messaging halted (stop request)"
    from .billing import messaging_block
    if (billing_reason := messaging_block(db, business, template)):
        return billing_reason
    if customer.hardship_hold and not transactional:
        return "on hold: hardship case open"
    if customer.reminders_paused and not transactional:
        return "paused: customer reply awaiting review"
    if in_quiet_hours(business, customer, at):
        return "quiet hours"
    if transactional:
        return None
    if automated_count(db, customer, at - dt.timedelta(hours=24)) >= business.max_messages_per_day:
        return "daily message limit reached"
    if automated_count(db, customer, at - dt.timedelta(days=7)) >= business.max_messages_per_week:
        return "weekly message limit reached"
    if customer.preferred_hour is not None and local_now(customer, at).hour < customer.preferred_hour:
        return "before customer's preferred hour"
    return None


# ------------------------------------------------------------------ transport

def _graph_headers():
    return {"Authorization": f"Bearer {settings.whatsapp_token}"}


def _post(business: Business, payload: dict) -> tuple[str, str | None, str | None]:
    """Returns (status, external_id, error)."""
    phone_id = business.whatsapp_phone_number_id or settings.whatsapp_phone_number_id
    if not settings.whatsapp_token or not phone_id:
        return "simulated", None, None
    try:
        r = httpx.post(f"https://graph.facebook.com/{settings.whatsapp_api_version}/{phone_id}/messages",
                       json={"messaging_product": "whatsapp", **payload}, headers=_graph_headers(), timeout=30)
        if r.status_code >= 400:
            return "failed", None, r.text[:500]
        return "sent", r.json().get("messages", [{}])[0].get("id"), None
    except httpx.HTTPError as e:
        return "failed", None, str(e)[:500]


def download_media(media_id: str) -> tuple[bytes, str] | None:
    """Fetch an image/document a customer sent on WhatsApp (used for hardship evidence)."""
    if not settings.whatsapp_token:
        return None
    try:
        meta = httpx.get(f"https://graph.facebook.com/{settings.whatsapp_api_version}/{media_id}",
                         headers=_graph_headers(), timeout=30).json()
        r = httpx.get(meta["url"], headers=_graph_headers(), timeout=60)
        r.raise_for_status()
        return r.content, meta.get("mime_type", r.headers.get("content-type", "application/octet-stream"))
    except (httpx.HTTPError, KeyError, ValueError):
        return None


def send_sms(db: Session, business: Business, customer: Customer, text: str, *, template=None, category=None,
             reminder_id=None, user=None, fallback_of: Message | None = None) -> Message:
    body = sms.fit(text, marketing=category == "marketing")
    msg = Message(business_id=business.id, customer_id=customer.id, direction="out", channel="sms", body=body,
                  template=template, pricing_category=category or "service", reminder_id=reminder_id,
                  sent_by=getattr(user, "id", None), fallback_of_id=fallback_of.id if fallback_of else None)
    msg.status, msg.external_id, msg.error = sms.send(customer.phone, body)
    db.add(msg)
    return msg


def is_policy_block(msg: Message) -> bool:
    return bool(msg.error and msg.error.startswith("blocked by policy"))


def sms_fallback(db: Session, business: Business, failed: Message) -> Message | None:
    """Send the same content by SMS after a WhatsApp delivery failure (not after a policy block)."""
    if not business.sms_fallback_enabled or failed.channel != "whatsapp" or is_policy_block(failed):
        return None
    if db.scalar(select(Message.id).where(Message.fallback_of_id == failed.id)):
        return None
    customer = failed.customer
    if not customer or not customer.phone or customer.deleted:
        return None
    return send_sms(db, business, customer, failed.body, template=failed.template,
                    category=failed.pricing_category, reminder_id=failed.reminder_id, fallback_of=failed)


def send_template(db: Session, business: Business, customer: Customer, template: str, params: list, *,
                  reminder_id=None, user=None, enforce_policy=True) -> Message:
    """Send a template on the customer's channel; falls back to SMS if WhatsApp fails."""
    category, _ = TEMPLATES[template]
    body = render(template, params)
    if enforce_policy and (reason := policy_check(db, business, customer, template=template)):
        msg = Message(business_id=business.id, customer_id=customer.id, direction="out", channel="whatsapp",
                      body=body, template=template, pricing_category=category, reminder_id=reminder_id,
                      sent_by=getattr(user, "id", None), status="failed", error=f"blocked by policy: {reason}")
        db.add(msg)
        return msg
    if customer.preferred_channel == "sms":
        return send_sms(db, business, customer, body, template=template, category=category,
                        reminder_id=reminder_id, user=user)
    msg = Message(business_id=business.id, customer_id=customer.id, direction="out", channel="whatsapp",
                  body=body, template=template, pricing_category=category, reminder_id=reminder_id,
                  sent_by=getattr(user, "id", None))
    msg.status, msg.external_id, msg.error = _post(business, {
        "to": customer.phone, "type": "template",
        "template": {"name": template, "language": {"code": "en"},
                     "components": [{"type": "body",
                                     "parameters": [{"type": "text", "text": str(p)} for p in params]}]}})
    db.add(msg)
    db.flush()
    if msg.status == "failed" and (fb := sms_fallback(db, business, msg)) is not None and fb.status != "failed":
        return fb
    return msg


def send_text(db: Session, business: Business, customer: Customer, text: str, user=None, channel: str = "auto") -> Message:
    """Staff reply from the shared inbox. WhatsApp free-form needs the 24h window; SMS has no window."""
    if customer.deleted or not customer.phone:
        msg = Message(business_id=business.id, customer_id=customer.id, direction="out", channel="whatsapp",
                      body=text, pricing_category="service", sent_by=getattr(user, "id", None),
                      status="failed", error="customer has no phone number")
        db.add(msg)
        return msg
    use_sms = channel == "sms" or (channel == "auto" and (customer.preferred_channel == "sms"
                                                          or customer.last_inbound_channel == "sms"))
    if use_sms:
        return send_sms(db, business, customer, text, user=user)
    msg = Message(business_id=business.id, customer_id=customer.id, direction="out", channel="whatsapp",
                  body=text, pricing_category="service", sent_by=getattr(user, "id", None))
    if not service_window_open(customer):
        msg.status, msg.error = "failed", "outside the 24-hour WhatsApp window: send a template or use SMS"
    else:
        msg.status, msg.external_id, msg.error = _post(business, {"to": customer.phone, "type": "text",
                                                                   "text": {"body": text}})
    db.add(msg)
    return msg


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    if not settings.whatsapp_app_secret:
        return True  # not configured (development); production must set WHATSAPP_APP_SECRET
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(settings.whatsapp_app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.split("=", 1)[1])


def message_cost(business: Business, msg: Message) -> Decimal:
    if msg.direction != "out" or msg.status not in ("sent", "delivered", "read", "simulated"):
        return Decimal(0)
    if msg.channel == "sms":
        return Decimal(business.cost_sms or 0)
    return {"utility": business.cost_utility, "marketing": business.cost_marketing}.get(
        msg.pricing_category or "", business.cost_service) or Decimal(0)
