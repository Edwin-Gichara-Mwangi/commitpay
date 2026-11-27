"""SMS transport (Africa's Talking), used as the fallback channel when WhatsApp cannot deliver
and for customers who prefer SMS. Without AT_API_KEY messages are recorded as ``simulated``."""
from __future__ import annotations

import httpx

from ..config import settings

MAX_LEN = 459  # three concatenated SMS parts


def endpoint() -> str:
    host = "api.africastalking.com" if settings.at_env == "production" else "api.sandbox.africastalking.com"
    return f"https://{host}/version1/messaging"


def fit(text: str, marketing: bool = False) -> str:
    suffix = " Reply STOP to opt out." if marketing else ""
    body = " ".join(text.split())
    if len(body) + len(suffix) > MAX_LEN:
        body = body[:MAX_LEN - len(suffix) - 1].rstrip() + "…"
    return body + suffix


def send(phone: str, text: str) -> tuple[str, str | None, str | None]:
    """Returns (status, external_id, error)."""
    if not settings.at_api_key:
        return "simulated", None, None
    data = {"username": settings.at_username, "to": "+" + phone.lstrip("+"), "message": text}
    if settings.at_sender_id:
        data["from"] = settings.at_sender_id
    try:
        r = httpx.post(endpoint(), data=data, timeout=30,
                       headers={"apiKey": settings.at_api_key, "Accept": "application/json"})
        if r.status_code >= 400:
            return "failed", None, r.text[:500]
        rec = (r.json().get("SMSMessageData", {}).get("Recipients") or [{}])[0]
        if rec.get("status") not in ("Success", "Sent", "Queued"):
            return "failed", rec.get("messageId"), str(rec.get("status"))
        return "sent", rec.get("messageId"), None
    except (httpx.HTTPError, ValueError) as e:
        return "failed", None, str(e)[:500]


# Africa's Talking delivery-report statuses -> our message statuses
DELIVERY_STATUS = {"Success": "delivered", "Sent": "sent", "Buffered": "sent", "Submitted": "sent",
                   "Failed": "failed", "Rejected": "failed"}
