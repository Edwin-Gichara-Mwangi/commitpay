"""Minimal forward migration: create new tables and add any columns missing from existing ones.

Enough for additive releases like phase 2. Use Alembic once destructive changes are needed.
"""
from sqlalchemy import inspect, text

from .db import Base


def _default_sql(col, dialect: str) -> str | None:
    d = col.default
    if d is None or not getattr(d, "is_scalar", False):
        return None
    v = d.arg
    if isinstance(v, bool):
        return ("TRUE" if v else "FALSE") if dialect == "postgresql" else ("1" if v else "0")
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def upgrade(engine) -> list[str]:
    from . import models  # noqa: F401
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    done = []
    with engine.begin() as conn:
        for table in Base.metadata.tables.values():
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}'
                dflt = _default_sql(col, engine.dialect.name)
                if dflt is not None:
                    ddl += f" DEFAULT {dflt}"
                conn.execute(text(ddl))
                done.append(f"{table.name}.{col.name}")
        # Data steps for columns added this run
        if "payments.receipt_status" in done:  # don't send receipts for payments made before the upgrade
            conn.execute(text("UPDATE payments SET receipt_status = 'legacy'"))
    return done
