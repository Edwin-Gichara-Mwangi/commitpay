"""Audit trail: every change to a record goes through ``log``."""
from sqlalchemy.orm import Session

from ..models import AuditLog


def _jsonable(v):
    from decimal import Decimal
    import datetime as dt
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def log(db: Session, business_id, action: str, entity: str, entity_id=None, detail=None, user=None,
        actor: str | None = None) -> AuditLog:
    entry = AuditLog(business_id=business_id, user_id=getattr(user, "id", None),
                     actor=actor or getattr(user, "email", None) or "system",
                     action=action, entity=entity, entity_id=entity_id, detail=_jsonable(detail))
    db.add(entry)
    return entry
