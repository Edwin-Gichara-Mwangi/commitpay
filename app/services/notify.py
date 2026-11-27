"""Staff notifications. Priority 1 = act now (prospect ready to pay, stop request, overpayment...)."""
from sqlalchemy.orm import Session

from ..models import Notification


def notify(db: Session, business_id: int, kind: str, text: str, priority: int = 2, link: str | None = None):
    n = Notification(business_id=business_id, kind=kind, text=text, priority=priority, link=link)
    db.add(n)
    return n
