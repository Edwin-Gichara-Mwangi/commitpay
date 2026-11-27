"""Relational data model.

Every business-owned table carries ``business_id`` so that the records of several
businesses are held separately in one database (multi-tenancy from the outset).
Money is stored as Numeric(14, 2) and handled as ``Decimal`` in code.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (JSON, Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text,
                        UniqueConstraint, Index)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base
from . import security

Money = Numeric(14, 2, asdecimal=True)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class TimestampMixin:
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, onupdate=now)


# ============================================================ tenancy & users

class Business(TimestampMixin, Base):
    __tablename__ = "businesses"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    paybill: Mapped[str | None] = mapped_column(String(20), unique=True)  # M-Pesa BusinessShortCode
    whatsapp_phone_number_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    callback_token: Mapped[str] = mapped_column(String(64), default=lambda: security.new_token(24))
    timezone: Mapped[str] = mapped_column(String(64), default="Africa/Nairobi")
    # Messaging policy
    reminder_offsets: Mapped[list] = mapped_column(JSON, default=lambda: [-3, 0, 3, 7])  # days rel. to due date
    quiet_start: Mapped[int] = mapped_column(Integer, default=21)  # hour, customer local time
    quiet_end: Mapped[int] = mapped_column(Integer, default=8)
    max_messages_per_day: Mapped[int] = mapped_column(Integer, default=1)
    max_messages_per_week: Mapped[int] = mapped_column(Integer, default=3)
    max_followups_per_inquiry: Mapped[int] = mapped_column(Integer, default=4)
    followup_interval_days: Mapped[int] = mapped_column(Integer, default=3)
    commitment_grace_days: Mapped[int] = mapped_column(Integer, default=1)
    # Price per delivered message (KES) - for cost reporting
    cost_utility: Mapped[Decimal] = mapped_column(Money, default=Decimal("0.60"))
    cost_marketing: Mapped[Decimal] = mapped_column(Money, default=Decimal("2.80"))
    cost_service: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    # Retention (days) for message bodies of closed accounts
    retention_days: Mapped[int] = mapped_column(Integer, default=365 * 7)
    # --- phase 2 ---
    cost_sms: Mapped[Decimal] = mapped_column(Money, default=Decimal("0.80"))
    sms_fallback_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    send_receipts: Mapped[bool] = mapped_column(Boolean, default=True)
    # Formal review of opt-out requests: only switch on after legal review
    optout_review_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence_link_days: Mapped[int] = mapped_column(Integer, default=7)
    evidence_retention_days: Mapped[int] = mapped_column(Integer, default=180)
    # --- later phases ---
    industry: Mapped[str] = mapped_column(String(20), default="land")  # land|furniture|interiors|solar|other
    stk_on_commitment_due: Mapped[bool] = mapped_column(Boolean, default=False)  # M-Pesa prompt on promised day
    plan_code: Mapped[str] = mapped_column(String(20), default="trial")
    trial_ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    period_start: Mapped[dt.datetime | None] = mapped_column(DateTime)
    period_end: Mapped[dt.datetime | None] = mapped_column(DateTime)


class User(TimestampMixin, Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="staff")  # owner|admin|staff|viewer
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[dt.datetime | None] = mapped_column(DateTime)
    phone: Mapped[str | None] = mapped_column(String(20))  # for subscription payment prompts
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    business: Mapped[Business] = relationship()


# ============================================================ offering

class Project(TimestampMixin, Base):
    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("business_id", "code"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(6))  # short code used in account references
    location: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    plots: Mapped[list["Plot"]] = relationship(back_populates="project", order_by="Plot.number")
    business: Mapped[Business] = relationship()
    plans: Mapped[list["PaymentPlan"]] = relationship(back_populates="project")


class Plot(TimestampMixin, Base):
    __tablename__ = "plots"
    __table_args__ = (UniqueConstraint("project_id", "number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    number: Mapped[str] = mapped_column(String(20))
    size: Mapped[str | None] = mapped_column(String(50))
    price: Mapped[Decimal] = mapped_column(Money)  # cash price
    status: Mapped[str] = mapped_column(String(20), default="available")  # available|reserved|sold
    project: Mapped[Project] = relationship(back_populates="plots")

    @property
    def label(self) -> str:
        from .services.industries import term
        return f"{self.project.name} - {term(self.project.business, 'item')} {self.number}"


class PaymentPlan(TimestampMixin, Base):
    __tablename__ = "payment_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(String(100))
    months: Mapped[int] = mapped_column(Integer)  # 0 = cash
    # Price under this plan: either a fixed price or the plot price plus a markup percentage
    price: Mapped[Decimal | None] = mapped_column(Money)
    markup_pct: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    min_deposit: Mapped[Decimal] = mapped_column(Money)
    min_deposit_pct: Mapped[Decimal | None] = mapped_column(Money)  # if set, minimum deposit = % of the price
    # monthly: deposit + equal monthly instalments. milestones: [{"label", "pct", "days"}] e.g. 60% on order, 40% on delivery
    kind: Mapped[str] = mapped_column(String(20), default="monthly")
    milestones: Mapped[list | None] = mapped_column(JSON)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    project: Mapped[Project] = relationship(back_populates="plans")

    def min_deposit_for(self, price: Decimal) -> Decimal:
        if self.kind == "milestones" and self.milestones:
            return (Decimal(price) * Decimal(str(self.milestones[0]["pct"])) / 100).quantize(Decimal("1"))
        if self.min_deposit_pct is not None:
            return (Decimal(price) * Decimal(self.min_deposit_pct) / 100).quantize(Decimal("1"))
        return Decimal(self.min_deposit)

    def price_for(self, plot: Plot) -> Decimal:
        if self.price is not None:
            return Decimal(self.price)
        return (Decimal(plot.price) * (Decimal(100) + Decimal(self.markup_pct)) / 100).quantize(Decimal("1"))


# ============================================================ customers

class Customer(TimestampMixin, Base):
    """One person. Whether they appear in the inquiry or client section is derived:
    a customer with at least one payment on a sale is a client."""
    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    name_norm: Mapped[str] = mapped_column(String(200), index=True)
    phone_enc: Mapped[str | None] = mapped_column(Text)
    phone_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    email_enc: Mapped[str | None] = mapped_column(Text)
    email_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    national_id_enc: Mapped[str | None] = mapped_column(Text)
    national_id_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    country: Mapped[str | None] = mapped_column(String(60))
    timezone: Mapped[str] = mapped_column(String(64), default="Africa/Nairobi")
    preferred_channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    preferred_hour: Mapped[int | None] = mapped_column(Integer)  # preferred local hour for reminders
    # Consent (Data Protection Act, 2019)
    consent_given: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    consent_source: Mapped[str | None] = mapped_column(String(200))
    # Messaging state
    automation_halted: Mapped[bool] = mapped_column(Boolean, default=False)  # stop request
    halted_reason: Mapped[str | None] = mapped_column(String(200))
    reminders_paused: Mapped[bool] = mapped_column(Boolean, default=False)  # reply under review
    hardship_hold: Mapped[bool] = mapped_column(Boolean, default=False)  # open hardship case: no reminders
    # After a stop request: "none" (default) or "essential" (receipts/statements only; set by opt-out review)
    messaging_scope: Mapped[str] = mapped_column(String(20), default="all")
    last_inbound_channel: Mapped[str | None] = mapped_column(String(20))
    last_inbound_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    sales: Mapped[list["Sale"]] = relationship(back_populates="customer")
    inquiries: Mapped[list["Inquiry"]] = relationship(back_populates="customer")

    # encrypted accessors
    @property
    def phone(self) -> str | None:
        return security.decrypt(self.phone_enc)

    @phone.setter
    def phone(self, value: str | None):
        p = security.normalize_phone(value)
        self.phone_enc = security.encrypt(p)
        self.phone_hash = security.lookup_hash(p)

    @property
    def email(self) -> str | None:
        return security.decrypt(self.email_enc)

    @email.setter
    def email(self, value: str | None):
        e = security.normalize_email(value)
        self.email_enc = security.encrypt(e)
        self.email_hash = security.lookup_hash(e)

    @property
    def national_id(self) -> str | None:
        return security.decrypt(self.national_id_enc)

    @national_id.setter
    def national_id(self, value: str | None):
        v = (value or "").strip().upper() or None
        self.national_id_enc = security.encrypt(v)
        self.national_id_hash = security.lookup_hash(v)

    @property
    def is_client(self) -> bool:
        return any(s.status != "cancelled" and s.payments for s in self.sales)

    @property
    def can_message(self) -> bool:
        return self.consent_given and not self.automation_halted and not self.deleted


class ConsentRecord(Base):
    __tablename__ = "consent_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    action: Mapped[str] = mapped_column(String(20))  # given|withdrawn|restored
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    source: Mapped[str | None] = mapped_column(String(200))  # e.g. "site visit form", "WhatsApp STOP"
    wording: Mapped[str | None] = mapped_column(Text)
    recorded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)


class Inquiry(TimestampMixin, Base):
    __tablename__ = "inquiries"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"))
    plot_id: Mapped[int | None] = mapped_column(ForeignKey("plots.id"))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("payment_plans.id"))
    source: Mapped[str | None] = mapped_column(String(60))  # walk-in, facebook, referral...
    # new | site_visit | quoted | ready_to_pay | converted | lost
    stage: Mapped[str] = mapped_column(String(20), default="new")
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|closed
    closed_reason: Mapped[str | None] = mapped_column(String(60))
    is_existing_client: Mapped[bool] = mapped_column(Boolean, default=False)  # existing-clients sub-section
    quoted_amount: Mapped[Decimal | None] = mapped_column(Money)
    site_visit_date: Mapped[dt.date | None] = mapped_column(Date)
    next_followup_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    followup_attempts: Mapped[int] = mapped_column(Integer, default=0)
    converted_sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    notes: Mapped[str | None] = mapped_column(Text)
    customer: Mapped[Customer] = relationship(back_populates="inquiries")
    project: Mapped[Project | None] = relationship()
    plot: Mapped[Plot | None] = relationship()
    plan: Mapped[PaymentPlan | None] = relationship()


# ============================================================ sales & money

class Sale(TimestampMixin, Base):
    __tablename__ = "sales"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    plot_id: Mapped[int] = mapped_column(ForeignKey("plots.id"))
    plan_id: Mapped[int] = mapped_column(ForeignKey("payment_plans.id"))
    inquiry_id: Mapped[int | None] = mapped_column(ForeignKey("inquiries.id"))
    account_ref: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    price: Mapped[Decimal] = mapped_column(Money)
    min_deposit: Mapped[Decimal] = mapped_column(Money)
    start_date: Mapped[dt.date] = mapped_column(Date)
    # active | cleared | overpaid | cancelled ; disputed is a separate flag so balance logic stays simple
    status: Mapped[str] = mapped_column(String(20), default="active")
    disputed: Mapped[bool] = mapped_column(Boolean, default=False)
    cleared_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    customer: Mapped[Customer] = relationship(back_populates="sales")
    plot: Mapped[Plot] = relationship()
    plan: Mapped[PaymentPlan] = relationship()
    installments: Mapped[list["Installment"]] = relationship(back_populates="sale", order_by="Installment.seq",
                                                             cascade="all, delete-orphan")
    payments: Mapped[list["Payment"]] = relationship(back_populates="sale", order_by="Payment.trans_time")


class Installment(Base):
    __tablename__ = "installments"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)  # 0 = deposit
    kind: Mapped[str] = mapped_column(String(20))  # deposit|instalment|milestone
    label: Mapped[str | None] = mapped_column(String(60))  # milestone name, e.g. "On delivery"
    due_date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(Money)
    sale: Mapped[Sale] = relationship(back_populates="installments")


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"), index=True)
    trans_id: Mapped[str] = mapped_column(String(40), unique=True)  # M-Pesa TransID or MANUAL-xxx
    amount: Mapped[Decimal] = mapped_column(Money)
    bill_ref: Mapped[str | None] = mapped_column(String(40))
    msisdn_masked: Mapped[str | None] = mapped_column(String(40))
    payer_name: Mapped[str | None] = mapped_column(String(200))
    trans_time: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    source: Mapped[str] = mapped_column(String(20), default="mpesa")  # mpesa|manual|bank
    status: Mapped[str] = mapped_column(String(20), default="matched")  # matched|unmatched|allocated|refunded
    allocated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    raw: Mapped[dict | None] = mapped_column(JSON)
    receipt_status: Mapped[str | None] = mapped_column(String(20))  # None = not yet, sent, skipped
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    sale: Mapped[Sale | None] = relationship(back_populates="payments")


class Commitment(TimestampMixin, Base):
    """A dated promise to pay, usually extracted from a customer reply and confirmed by staff."""
    __tablename__ = "commitments"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    inquiry_id: Mapped[int | None] = mapped_column(ForeignKey("inquiries.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    due_date: Mapped[dt.date] = mapped_column(Date, index=True)
    # Payments recorded on the account before this commitment was made, so the check only counts new money
    baseline_paid: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    # pending | fulfilled | missed | cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    tentative: Mapped[bool] = mapped_column(Boolean, default=False)  # "I'll try to..." - a miss is low priority
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    source_message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    customer: Mapped[Customer] = relationship()
    sale: Mapped[Sale | None] = relationship()


# ============================================================ messaging & AI

class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # in|out
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    body: Mapped[str] = mapped_column(Text)
    template: Mapped[str | None] = mapped_column(String(60))
    pricing_category: Mapped[str | None] = mapped_column(String(20))  # utility|marketing|service
    # queued|sent|delivered|read|failed|received|simulated
    status: Mapped[str] = mapped_column(String(20), default="queued")
    external_id: Mapped[str | None] = mapped_column(String(120), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    reminder_id: Mapped[int | None] = mapped_column(ForeignKey("reminders.id"))
    sent_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    handled: Mapped[bool] = mapped_column(Boolean, default=False)  # inbound: staff has dealt with it
    fallback_of_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))  # SMS sent because WhatsApp failed
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)
    customer: Mapped[Customer | None] = relationship()


class AIProposal(TimestampMixin, Base):
    """Output of the AI engine for one inbound message. Never changes records by itself:
    staff confirm (optionally after correcting) and deterministic rules then apply it."""
    __tablename__ = "ai_proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    engine: Mapped[str] = mapped_column(String(40))  # rules | claude-...
    category: Mapped[str] = mapped_column(String(40))
    confidence: Mapped[float] = mapped_column(default=0.0)
    evidence: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    extracted: Mapped[dict] = mapped_column(JSON, default=dict)
    proposed_actions: Mapped[list] = mapped_column(JSON, default=list)
    validation_notes: Mapped[list] = mapped_column(JSON, default=list)
    # pending | confirmed | corrected | dismissed | auto_applied | auto_confirmed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    auto_reason: Mapped[str | None] = mapped_column(Text)  # why autonomy did / did not apply it
    auto_reverted: Mapped[bool] = mapped_column(Boolean, default=False)  # staff undid an automatic action
    applied: Mapped[list] = mapped_column(JSON, default=list)  # records created, so they can be undone
    final_category: Mapped[str | None] = mapped_column(String(40))  # staff label, used for AI evaluation
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    message: Mapped[Message] = relationship()
    customer: Mapped[Customer | None] = relationship()


class Reminder(Base):
    __tablename__ = "reminders"
    __table_args__ = (Index("ix_reminder_due", "status", "scheduled_for"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    installment_id: Mapped[int | None] = mapped_column(ForeignKey("installments.id"))
    commitment_id: Mapped[int | None] = mapped_column(ForeignKey("commitments.id"))
    inquiry_id: Mapped[int | None] = mapped_column(ForeignKey("inquiries.id"))
    kind: Mapped[str] = mapped_column(String(30))  # before_due|due_today|overdue|commitment|inquiry_followup
    offset_days: Mapped[int] = mapped_column(Integer, default=0)
    scheduled_for: Mapped[dt.date] = mapped_column(Date)
    # scheduled | sent | skipped | cancelled
    status: Mapped[str] = mapped_column(String(20), default="scheduled")
    skip_reason: Mapped[str | None] = mapped_column(String(200))
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    priority: Mapped[int] = mapped_column(Integer, default=2)  # 1 = act now
    kind: Mapped[str] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(String(200))
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int | None] = mapped_column(ForeignKey("businesses.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    actor: Mapped[str] = mapped_column(String(60), default="system")  # user email, "mpesa", "scheduler"...
    action: Mapped[str] = mapped_column(String(60))
    entity: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict | None] = mapped_column(JSON)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, index=True)


# ============================================================ phase 2: cases, autonomy

class AutonomyRule(Base):
    """Per business and category: may the AI act without prior confirmation?"""
    __tablename__ = "autonomy_rules"
    __table_args__ = (UniqueConstraint("business_id", "category"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    category: Mapped[str] = mapped_column(String(40))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    min_confidence: Mapped[float] = mapped_column(default=0.85)
    min_precision: Mapped[float] = mapped_column(default=0.95)  # measured agreement with staff
    min_samples: Mapped[int] = mapped_column(Integer, default=30)
    holdout_pct: Mapped[float] = mapped_column(default=0.10)  # share still sent to staff, to keep measuring
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now, onupdate=now)


class HardshipCase(TimestampMixin, Base):
    __tablename__ = "hardship_cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("ai_proposals.id"))
    # open | evidence_requested | evidence_received | approved | declined | closed
    status: Mapped[str] = mapped_column(String(30), default="open")
    summary: Mapped[str | None] = mapped_column(Text)
    upload_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    token_expires: Mapped[dt.datetime | None] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(Text)
    arrangement: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    customer: Mapped[Customer] = relationship()
    sale: Mapped[Sale | None] = relationship()
    evidence: Mapped[list["Evidence"]] = relationship(back_populates="case", order_by="Evidence.uploaded_at")

    @property
    def is_open(self) -> bool:
        return self.status in ("open", "evidence_requested", "evidence_received")


class Evidence(Base):
    """A file supporting a hardship claim. Stored encrypted on disk, readable only by admins."""
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("hardship_cases.id"), index=True)
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(60))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    path: Mapped[str | None] = mapped_column(String(300))  # None once deleted under the retention policy
    source: Mapped[str] = mapped_column(String(20))  # customer_link | whatsapp | staff
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    case: Mapped[HardshipCase] = relationship(back_populates="evidence")


class Complaint(TimestampMixin, Base):
    __tablename__ = "complaints"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("ai_proposals.id"))
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | in_progress | resolved
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    resolution: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    customer: Mapped[Customer] = relationship()
    assignee: Mapped[User | None] = relationship()


class OptOutReview(TimestampMixin, Base):
    """Formal review of a stop request. Messaging stays halted unless a reviewer records a decision."""
    __tablename__ = "optout_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    request_text: Mapped[str | None] = mapped_column(Text)
    balance_at_request: Mapped[Decimal | None] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | decided
    # uphold | essential_only | consent_restored
    decision: Mapped[str | None] = mapped_column(String(30))
    basis: Mapped[str | None] = mapped_column(Text)  # legal basis / evidence for the decision
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    customer: Mapped[Customer] = relationship()


# ============================================================ later phases: payment prompts, billing

class PaymentLink(Base):
    """A private page where a buyer (or a relative paying for them) can request an M-Pesa prompt."""
    __tablename__ = "payment_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    sale: Mapped[Sale] = relationship()


class PaymentRequest(Base):
    """An M-Pesa STK push (Lipa na M-Pesa Online) prompt sent to a phone."""
    __tablename__ = "payment_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(20), default="sale")  # sale | subscription
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"), index=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"))
    commitment_id: Mapped[int | None] = mapped_column(ForeignKey("commitments.id"))
    link_id: Mapped[int | None] = mapped_column(ForeignKey("payment_links.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    phone_masked: Mapped[str] = mapped_column(String(20))
    account_ref: Mapped[str] = mapped_column(String(20))
    callback_token: Mapped[str] = mapped_column(String(64), unique=True)
    checkout_request_id: Mapped[str | None] = mapped_column(String(80), index=True)
    # pending | paid | cancelled | failed | no_response
    status: Mapped[str] = mapped_column(String(20), default="pending")
    result_desc: Mapped[str | None] = mapped_column(String(300))
    mpesa_receipt: Mapped[str | None] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(20), default="staff")  # staff | link | commitment | billing
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    sale: Mapped[Sale | None] = relationship()


class Invoice(Base):
    """Monthly subscription invoice: plan fee plus messages beyond the plan's allowance."""
    __tablename__ = "invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    number: Mapped[str] = mapped_column(String(30), unique=True)
    plan_code: Mapped[str] = mapped_column(String(20))
    period_start: Mapped[dt.datetime] = mapped_column(DateTime)
    period_end: Mapped[dt.datetime] = mapped_column(DateTime)
    base_fee: Mapped[Decimal] = mapped_column(Money)
    messages_used: Mapped[int] = mapped_column(Integer, default=0)
    messages_included: Mapped[int] = mapped_column(Integer, default=0)
    overage_fee: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    total: Mapped[Decimal] = mapped_column(Money)
    due_date: Mapped[dt.date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | paid | void
    paid_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    paid_ref: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=now)
    business: Mapped[Business] = relationship()
