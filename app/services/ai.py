"""AI engine: classify a customer reply, extract amounts and dates, propose an action.

Two interchangeable engines produce the same ``Interpretation``:

* ``RuleEngine`` - deterministic patterns, no external calls. Always available; used as the fallback.
* ``ClaudeEngine`` - Claude via the Anthropic API with a strict JSON schema. Used when ANTHROPIC_API_KEY is set.

Neither engine touches the database. ``validate`` then applies deterministic business rules
(remainder arithmetic, date sanity, balance limits) and produces the proposed actions staff confirm.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation

from dateutil.relativedelta import relativedelta

from ..config import settings

log = logging.getLogger(__name__)

CATEGORIES = {
    "payment_commitment": "Payment commitment",
    "tentative_commitment": "Tentative commitment",
    "already_paid": "Claims already paid",
    "extension_request": "Extension request",
    "hardship": "Hardship claim (Priority 1)",
    "dispute": "Dispute (amount, terms, property)",
    "complaint": "Complaint about service",
    "withdrawal_of_interest": "Withdrawal of interest",
    "stop_request": "Request to stop messages",
    "unclear": "Unclear - needs staff",
}
# The six first-release categories; phase 2 added the other four.
MVP_CATEGORIES = ("payment_commitment", "already_paid", "extension_request", "dispute", "stop_request", "unclear")
HIGH_STAKES = ("payment_commitment", "stop_request", "hardship")


@dataclass
class ExtractedCommitment:
    amount: Decimal | None = None
    date: dt.date | None = None
    is_remainder: bool = False
    text: str = ""


@dataclass
class Interpretation:
    category: str
    confidence: float
    evidence: str
    summary: str
    engine: str
    commitments: list[ExtractedCommitment] = field(default_factory=list)
    claimed_amount: Decimal | None = None
    claimed_date: dt.date | None = None
    mpesa_code: str | None = None
    claims_cleared: bool = False
    requested_date: dt.date | None = None
    ready_to_pay: bool = False

    def extracted_json(self) -> dict:
        def conv(v):
            if isinstance(v, Decimal):
                return float(v)
            if isinstance(v, dt.date):
                return v.isoformat()
            return v
        d = asdict(self)
        d["commitments"] = [{k: conv(v) for k, v in c.items()} for c in d["commitments"]]
        return {k: conv(v) if not isinstance(v, list) else v for k, v in d.items()
                if k not in ("category", "confidence", "evidence", "summary", "engine")}


@dataclass
class Context:
    """What the engine may know about the customer. Built by the inbox service."""
    today: dt.date
    customer_name: str = ""
    is_client: bool = False
    balance: Decimal | None = None
    arrears: Decimal | None = None
    next_due_amount: Decimal | None = None
    next_due_date: dt.date | None = None
    project: str | None = None


# =====================================================================  date & amount parsing

WEEKDAYS = {name: i for i, name in enumerate(
    ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])}
WEEKDAYS.update({k[:3]: v for k, v in list(WEEKDAYS.items())})
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MONTHS["sept"] = 9
_MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))


def _month_end(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _next_dom(today: dt.date, day: int) -> dt.date | None:
    for add in range(0, 3):
        base = today + relativedelta(months=add)
        try:
            cand = base.replace(day=day)
        except ValueError:
            continue
        if cand >= today:
            return cand
    return None


def parse_date(text: str, today: dt.date) -> dt.date | None:
    t = text.lower()
    if re.search(r"\bday after tomorrow\b", t):
        return today + dt.timedelta(days=2)
    if re.search(r"\b(tomorrow|tmrw|tmr|kesho)\b", t):
        return today + dt.timedelta(days=1)
    if re.search(r"\b(today|leo|tonight|later today|this evening)\b", t):
        return today
    if re.search(r"\bend of next month|next month end|end next month\b", t):
        return _month_end(today + relativedelta(months=1))
    if re.search(r"\b(end of (the |this )?month|month[- ]end|end month|mwisho wa mwezi|payday|pay day|"
                 r"when i get paid|salary|end of month)\b", t):
        return _month_end(today)
    m = re.search(r"\bin (\d{1,2}|a|one|two|three) (day|days|week|weeks)\b", t)
    if m:
        n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(m.group(1)) or int(m.group(1))
        return today + dt.timedelta(days=n * (7 if m.group(2).startswith("week") else 1))
    if re.search(r"\bnext week\b", t):
        return today + dt.timedelta(days=7 - today.weekday())  # next Monday
    if re.search(r"\b(this )?weekend\b", t):
        return today + dt.timedelta(days=(5 - today.weekday()) % 7)
    if re.search(r"\b(beginning|start|early) of next month\b", t) or re.search(r"\bnext month\b", t):
        return (today + relativedelta(months=1)).replace(day=5)
    # explicit: 15/12, 15/12/2026, 2026-12-15
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        y = y + 2000 if y < 100 else y
        try:
            cand = dt.date(y, mo, d)
            if not m.group(3) and cand < today:
                cand = cand.replace(year=y + 1)
            return cand
        except ValueError:
            pass
    m = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_RE})\b", t) or \
        re.search(rf"\b({_MONTH_RE})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", t)
    if m:
        a, b = m.group(1), m.group(2)
        day, mon = (int(a), MONTHS[b]) if a.isdigit() else (int(b), MONTHS[a])
        try:
            cand = dt.date(today.year, mon, day)
            return cand if cand >= today else cand.replace(year=today.year + 1)
        except ValueError:
            pass
    m = re.search(rf"\b(?:until|till|by|in|end of|before)\s+({_MONTH_RE})\b", t)
    if m:  # bare month: "until January" -> last day of that month
        mon = MONTHS[m.group(1)]
        y = today.year if mon >= today.month else today.year + 1
        return _month_end(dt.date(y, mon, 1))
    m = re.search(r"\b(next )?(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun)\b", t)
    if m:
        wd = WEEKDAYS[m.group(2)]
        delta = (wd - today.weekday()) % 7
        if m.group(1) and delta == 0:
            delta = 7
        return today + dt.timedelta(days=delta)
    m = re.search(r"\b(?:on |by |before )?(?:the )?(\d{1,2})(st|nd|rd|th)\b", t)
    if m:
        return _next_dom(today, int(m.group(1)))
    return None


_AMOUNT_RE = re.compile(
    r"(?<![\w/])(?P<cur>kes|kshs?|shs?|sh\.|/=)?\s*(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<suf>k|m|thousand|million|bob|/=|/-)?(?![\w/])", re.I)


def parse_amounts(text: str) -> list[tuple[Decimal, str]]:
    out = []
    for m in _AMOUNT_RE.finditer(text):
        raw = m.group("num").replace(",", "")
        after = text[m.end():m.end() + 12].lower()
        before = text[max(0, m.start() - 12):m.start()].lower()
        if re.match(r"\s*(st|nd|rd|th)\b", after) or re.match(rf"\s*(of\s+)?({_MONTH_RE})\b", after) \
                or re.search(rf"({_MONTH_RE})\s*$", before) or re.match(r"\s*(day|days|week|weeks|month|months|pm|am)\b", after):
            continue
        try:
            val = Decimal(raw)
        except InvalidOperation:
            continue
        suf = (m.group("suf") or "").lower()
        if suf in ("k", "thousand"):
            val *= 1000
        elif suf in ("m", "million"):
            val *= 1_000_000
        if len(raw) >= 9 and "," not in m.group("num"):
            continue  # phone number / code
        if val < 100 and not suf and not m.group("cur"):
            continue  # "2 weeks", "3 plots"
        out.append((val.quantize(Decimal("1")), m.group(0).strip()))
    return out


MPESA_CODE_RE = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10}\b")
_REMAINDER_RE = re.compile(r"\b(the )?(rest|balance|remaining|remainder|everything|all of it|the whole amount|clear (it|the rest|everything))\b", re.I)


# =====================================================================  rule engine

PATTERNS = {
    "stop_request": r"\b(stop|unsubscribe|opt ?out|don'?t (text|message|contact|call|sms)|do not (text|message|contact)|"
                    r"stop (texting|messaging|sending)|remove me|leave me alone|no more messages|wacha)\b",
    "hardship": r"\b(lost my job|jobless|retrenched|laid off|redundan\w*|sick|ill|hospital\w*|admitted|surgery|funeral|"
                r"passed away|died|bereave\w*|accident|hard ?ship|no income|business (has )?(collapsed|failed)|medical|"
                r"emergency|struggling financially|sina pesa|nimefutwa kazi|mgonjwa|msiba)\b",
    "dispute": r"\b(wrong|not mine|never agreed|overcharg\w*|dispute\w*|fraud\w*|scam|refund|incorrect|double charged|"
               r"not correct|mistake|error in|i don'?t owe|unfair|lied|cheat\w*|not what (we|i) agreed)\b",
    "complaint": r"\b(complain\w*|rude|poor service|bad service|unprofessional|(nobody|no one|no-one) (answers|picks|responds|calls)|"
                 r"not picking|ignored|disappoint\w*|frustrat\w*|terrible|worst|customer care|harass\w*|"
                 r"your (staff|agent|office|people) (is|are|was|were))\b",
    "withdrawal_of_interest": r"\b(no longer interested|not interested|lost interest|changed my mind|withdraw\w*|pull out|"
                              r"(want|like) to cancel|cancel (my|the) (purchase|plot|order|booking|deal|reservation)|"
                              r"found another|bought elsewhere|not proceeding|won'?t proceed|sitaki tena)\b",
    "already_paid": r"\b(already (paid|sent|cleared)|i( have|'ve|’ve| had)? (already )?(paid|sent|cleared|deposited)|paid (it|yesterday|today|last)|"
                    r"just (paid|sent)|have cleared|transaction (code|id)|confirmation (code|message)|nimelipa|nimetuma)\b",
    "extension_request": r"\b(more time|extend|extension|give me (until|till|time|up to)|postpone|delay|grace period|"
                         r"can i pay (later|next)|push (it|the date)|reschedul\w*|bear with me|not able to pay|can'?t pay|"
                         r"cannot pay|struggling)\b",
    "payment_commitment": r"\b(i('ll| will| shall| am going to|'m going to)? (pay|send|clear|deposit|top up|transfer)|will (pay|send|clear)|"
                          r"going to (pay|send)|by (monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|end)|"
                          r"nitalipa|nitatuma|expect (it|payment|the money))\b",
    "tentative": r"\b(try|trying|hopefully|hope to|maybe|perhaps|possibly|might|if (all|things|everything) go(es)?|if i get|"
                 r"god willing|mungu akipenda|inshallah|insha'?allah|(we|i)'?ll see|will see|not sure|tutaona|nitajaribu)\b",
    "ready_to_pay": r"\b(yes|ready to (pay|proceed|buy|book|reserve)|i want (to buy|to book|to reserve|the plot)|"
                    r"send (me )?(the )?(account|paybill|payment details)|how do i pay|let'?s proceed|i'?m in)\b",
}
_PAY_VERB = re.compile(r"\b(pay|send|clear|deposit|transfer|lipa|tuma)\b")


class RuleEngine:
    name = "rules"

    def classify(self, text: str, ctx: Context) -> Interpretation:
        t = text.strip()
        low = t.lower()
        hits = {k: re.search(p, low) for k, p in PATTERNS.items()}
        amounts = parse_amounts(t)
        any_date = parse_date(t, ctx.today)
        code = MPESA_CODE_RE.search(t)

        def ev(key):
            m = hits.get(key)
            if not m:
                return t[:160]
            s = max(0, t.rfind(".", 0, m.start()) + 1)
            e = t.find(".", m.end())
            return t[s:e if e != -1 else len(t)].strip()[:200]

        def make(cat, conf, key, summary, **kw):
            return Interpretation(cat, conf, ev(key), summary, self.name, **kw)

        if hits["stop_request"] and not re.search(r"\b(stop by|won'?t stop|don'?t stop)\b", low):
            return make("stop_request", 0.95, "stop_request", "Customer asks not to be messaged.")
        if hits["hardship"]:
            return make("hardship", 0.8, "hardship", "Customer reports hardship; route to the administrator.",
                        requested_date=any_date if any_date and any_date > ctx.today else None)
        if hits["dispute"]:
            return make("dispute", 0.75, "dispute", "Customer disputes an amount, the terms or the property.")
        if hits["complaint"]:
            return make("complaint", 0.75, "complaint", "Customer complains about the service.")
        if hits["withdrawal_of_interest"]:
            who = "Prospect is no longer interested." if not ctx.is_client else "Client wants to withdraw from the purchase."
            return make("withdrawal_of_interest", 0.8, "withdrawal_of_interest", who)
        if hits["already_paid"] or (code and not hits["payment_commitment"]):
            amt = amounts[0][0] if amounts else None
            cleared = bool(re.search(r"\b(cleared|clear(ed)? (the |my )?balance|paid (in )?full|fully paid|finished paying)\b", low))
            return Interpretation("already_paid", 0.85 if hits["already_paid"] else 0.6,
                                  ev("already_paid") if hits["already_paid"] else code.group(0),
                                  "Customer says payment was already made" + (" in full." if cleared else "."),
                                  self.name, claimed_amount=amt, claimed_date=any_date if any_date and any_date <= ctx.today else None,
                                  mpesa_code=code.group(0) if code else None, claims_cleared=cleared)
        if hits["extension_request"]:
            return make("extension_request", 0.75, "extension_request", "Customer asks for more time.",
                        requested_date=any_date)
        commits = self._commitments(t, ctx)
        tentative = bool(hits["tentative"]) and bool(hits["payment_commitment"] or _PAY_VERB.search(low))
        if tentative:
            return make("tentative_commitment", 0.7, "tentative",
                        "Customer gives a tentative promise to pay.",
                        commitments=commits or [ExtractedCommitment(date=any_date, text=t[:80])])
        if hits["payment_commitment"] or (commits and any(c.date for c in commits) and amounts):
            conf = 0.85 if commits and all(c.date and (c.amount or c.is_remainder) for c in commits) else 0.6
            n = len(commits)
            return Interpretation("payment_commitment", conf, ev("payment_commitment") if hits["payment_commitment"] else t[:200],
                                  f"Customer commits to {n} payment{'s' if n != 1 else ''}.", self.name,
                                  commitments=commits or [ExtractedCommitment(date=any_date, text=t[:80])],
                                  ready_to_pay=not ctx.is_client)
        if hits["ready_to_pay"] and not ctx.is_client:
            return make("payment_commitment", 0.6, "ready_to_pay", "Prospect indicates they are ready to pay.",
                        commitments=[], ready_to_pay=True)
        return Interpretation("unclear", 0.5, t[:160], "Could not determine intent; staff to review.", self.name)

    @staticmethod
    def _commitments(text: str, ctx: Context) -> list[ExtractedCommitment]:
        clauses = [c.strip() for c in re.split(r"\band\b|;|\bthen\b|,(?!\d{3})|\.\s+|\bplus\b", text, flags=re.I) if c and c.strip()]
        rows: list[ExtractedCommitment] = []
        for c in clauses:
            amts = parse_amounts(c)
            rem = bool(_REMAINDER_RE.search(c))
            date = parse_date(c, ctx.today)
            if not amts and not rem and not date:
                continue
            if not amts and not rem and date and rows and rows[-1].date is None:
                rows[-1].date = date  # "I'll send 20k ... on Friday"
                continue
            if not amts and not rem:
                rows.append(ExtractedCommitment(date=date, text=c))
                continue
            if amts:
                for a, _ in amts:
                    rows.append(ExtractedCommitment(amount=a, date=date, text=c))
            else:
                rows.append(ExtractedCommitment(is_remainder=True, date=date, text=c))
        # inherit missing dates from the following clause ("50k and the rest on Friday" -> both Friday)
        for i, r in enumerate(rows):
            if r.date is None:
                later = next((x.date for x in rows[i + 1:] if x.date), None)
                r.date = later
        return rows


# =====================================================================  Claude engine

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["category", "confidence", "evidence", "summary", "commitments", "claimed_amount", "claimed_date",
                 "mpesa_code", "claims_cleared", "requested_date", "ready_to_pay"],
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "confidence": {"type": "number"},
        "evidence": {"type": "string"},
        "summary": {"type": "string"},
        "commitments": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["amount", "is_remainder", "date", "text"],
            "properties": {
                "amount": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "is_remainder": {"type": "boolean"},
                "date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "text": {"type": "string"}}}},
        "claimed_amount": {"anyOf": [{"type": "number"}, {"type": "null"}]},
        "claimed_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "mpesa_code": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "claims_cleared": {"type": "boolean"},
        "requested_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "ready_to_pay": {"type": "boolean"},
    },
}

SYSTEM_PROMPT = """You read WhatsApp replies that customers of a Kenyan land-selling company send in answer to payment \
reminders and sales follow-ups. Customers write in English, Swahili, Sheng or a mix. Your output is a proposal that a \
staff member will confirm or correct before anything changes; you never decide anything yourself.

Classify the reply into exactly one category:
- payment_commitment: a firm promise to pay (or a prospect says they are ready to pay / pay a deposit).
- tentative_commitment: a hedged promise ("I'll try", "hopefully", "if I get paid", "God willing").
- already_paid: the customer says they have already paid, sent money, or cleared the balance.
- extension_request: the customer asks for more time or a new date, without describing a hardship.
- hardship: the customer reports a hardship (job loss, illness, hospital, bereavement, accident, business failure, \
no income), whether or not they also ask for time.
- dispute: the customer disputes an amount, a payment, the plot, the title or the agreed terms.
- complaint: the customer complains about service or conduct (rude staff, no response, delays) without disputing money or terms.
- withdrawal_of_interest: the customer is no longer interested, wants to cancel the purchase or pull out.
- stop_request: the customer asks not to be contacted or messaged any more (in any wording or language).
- unclear: anything else, including greetings, questions, or mixed messages you cannot resolve.

Precedence when several apply: stop_request, then hardship, then dispute, then complaint, then withdrawal_of_interest, \
then the others. A firm date asked to be accepted as a new deadline is extension_request.

Extraction rules:
- commitments: one entry per separate promised payment, in order. amount is a number in KES (50k = 50000) or null if \
not stated. When the customer says "the rest", "the balance", "clear it" etc., set is_remainder true and amount null \
(the system computes the remainder itself). date is ISO YYYY-MM-DD resolved against TODAY, or null if no date was given. \
"End of the month" and "payday" mean the last day of the month. text is the words of that promise.
- evidence: copy the exact words from the reply that support the category.
- claimed_amount / claimed_date / mpesa_code / claims_cleared apply to already_paid; requested_date to \
extension_request and hardship. Fill commitments for payment_commitment and tentative_commitment.
- ready_to_pay: true only if the sender is a prospect (not yet a client) who indicates they want to pay or proceed.
- confidence: your probability (0 to 1) that the category is right.
- summary: one short sentence for staff."""


class ClaudeEngine:
    def __init__(self, model: str | None = None, api_key: str | None = None):
        import anthropic
        self.model = model or settings.ai_model
        self.name = self.model
        self.client = anthropic.Anthropic(api_key=api_key or settings.anthropic_api_key)

    def classify(self, text: str, ctx: Context) -> Interpretation:
        import anthropic
        facts = {
            "TODAY": ctx.today.isoformat() + f" ({ctx.today.strftime('%A')})",
            "sender_is_client": ctx.is_client,
            "outstanding_balance_kes": float(ctx.balance) if ctx.balance is not None else None,
            "arrears_kes": float(ctx.arrears) if ctx.arrears is not None else None,
            "next_due": f"KES {ctx.next_due_amount:,.0f} on {ctx.next_due_date}" if ctx.next_due_date else None,
        }
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content":
                           f"<context>{json.dumps(facts)}</context>\n<reply>{text}</reply>"}],
            )
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            log.warning("Claude call failed, using rule engine: %s", e)
            return _fallback(text, ctx, f"AI service unavailable ({type(e).__name__})")
        if resp.stop_reason == "refusal":
            return _fallback(text, ctx, "AI declined the request")
        raw = "".join(b.text for b in resp.content if b.type == "text")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return _fallback(text, ctx, "AI returned invalid output")
        return self._to_interp(data, resp.model)

    @staticmethod
    def _to_interp(d: dict, model: str) -> Interpretation:
        def dec(v):
            try:
                return Decimal(str(v)).quantize(Decimal("1")) if v is not None else None
            except InvalidOperation:
                return None

        def day(v):
            try:
                return dt.date.fromisoformat(v) if v else None
            except ValueError:
                return None
        cat = d.get("category") if d.get("category") in CATEGORIES else "unclear"
        return Interpretation(
            category=cat, confidence=max(0.0, min(1.0, float(d.get("confidence") or 0))),
            evidence=str(d.get("evidence") or "")[:500], summary=str(d.get("summary") or "")[:500], engine=model,
            commitments=[ExtractedCommitment(dec(c.get("amount")), day(c.get("date")), bool(c.get("is_remainder")),
                                             str(c.get("text") or "")[:200]) for c in d.get("commitments") or []],
            claimed_amount=dec(d.get("claimed_amount")), claimed_date=day(d.get("claimed_date")),
            mpesa_code=d.get("mpesa_code") or None, claims_cleared=bool(d.get("claims_cleared")),
            requested_date=day(d.get("requested_date")), ready_to_pay=bool(d.get("ready_to_pay")))


def _fallback(text: str, ctx: Context, why: str) -> Interpretation:
    r = RuleEngine().classify(text, ctx)
    r.summary = f"{r.summary} ({why}; rule engine used)"
    return r


def get_engine():
    if settings.anthropic_api_key:
        try:
            return ClaudeEngine()
        except Exception as e:  # pragma: no cover - import/config problems
            log.warning("Claude engine unavailable: %s", e)
    return RuleEngine()


# =====================================================================  validation (deterministic rules)

def validate(interp: Interpretation, ctx: Context) -> tuple[list[dict], list[str], float, int]:
    """Return (proposed_actions, validation_notes, adjusted_confidence, issues).

    ``issues`` counts problems found by the deterministic checks; autonomy never acts on a proposal with issues."""
    notes: list[str] = []
    actions: list[dict] = []
    issues = 0
    conf = interp.confidence
    today = ctx.today
    cat = interp.category

    if cat == "stop_request":
        actions.append({"type": "halt_messaging"})
        notes.append("Automated messaging was halted on receipt. Confirm to keep it halted, or correct the category to resume.")
    elif cat in ("payment_commitment", "tentative_commitment"):
        tentative = cat == "tentative_commitment"
        rows = interp.commitments
        fixed_total = sum((c.amount for c in rows if c.amount and not c.is_remainder), Decimal(0))
        for c in rows:
            amount, date = c.amount, c.date
            if c.is_remainder:
                if ctx.balance is None:
                    notes.append("'The rest' cannot be computed: no open balance on record.")
                    amount = None
                    issues += 1
                else:
                    amount = ctx.balance - fixed_total
                    if amount <= 0:
                        notes.append("Remainder is zero or negative after the other amounts; check the figures.")
                        amount = None
                        issues += 1
                    else:
                        notes.append(f"Remainder computed by the system: KES {ctx.balance:,.0f} - "
                                     f"KES {fixed_total:,.0f} = KES {amount:,.0f}.")
            elif amount is None:
                amount = ctx.arrears if ctx.arrears else ctx.next_due_amount
                issues += 1
                if amount:
                    notes.append(f"No amount stated; defaulted to the amount due (KES {amount:,.0f}).")
                    conf -= 0.1
            if date is None:
                notes.append("No date given for one commitment; staff must set it.")
                conf -= 0.15
                issues += 1
            elif date < today:
                notes.append(f"Date {date} is in the past; check it.")
                conf -= 0.15
                issues += 1
            elif date > today + dt.timedelta(days=400):
                notes.append(f"Date {date} is more than a year away; check it.")
                conf -= 0.1
                issues += 1
            if amount is not None and ctx.balance is not None and amount > ctx.balance:
                notes.append(f"KES {amount:,.0f} is more than the outstanding balance (KES {ctx.balance:,.0f}).")
                conf -= 0.1
                issues += 1
            if amount is not None and amount <= 0:
                amount = None
            actions.append({"type": "create_commitment", "amount": float(amount) if amount else None,
                            "date": date.isoformat() if date else None, "text": c.text, "tentative": tentative})
        if tentative:
            notes.append("Tentative: it is checked like any commitment, but a miss is a low-priority alert.")
        if interp.ready_to_pay and not ctx.is_client and not tentative:
            actions.append({"type": "mark_ready_to_pay"})
        if not actions:
            actions.append({"type": "staff_review"})
            issues += 1
    elif cat == "already_paid":
        actions.append({"type": "verify_payment"})
        if interp.claims_cleared:
            actions.append({"type": "verify_clearance"})
    elif cat == "extension_request":
        actions.append({"type": "escalate_extension",
                        "requested_date": interp.requested_date.isoformat() if interp.requested_date else None})
        notes.append("Only authorised staff can approve an extension or change payment terms.")
    elif cat == "hardship":
        actions.append({"type": "open_hardship_case",
                        "requested_date": interp.requested_date.isoformat() if interp.requested_date else None})
        actions.append({"type": "request_evidence"})
        notes.append("Priority 1: routed to the administrator. Reminders are held while the case is open.")
    elif cat == "dispute":
        actions.append({"type": "flag_dispute"})
        notes.append("Reminders for this account stay paused while the dispute is open.")
    elif cat == "complaint":
        actions.append({"type": "open_complaint"})
        notes.append("Logged as a service complaint; payment follow-up continues unless staff pause it.")
    elif cat == "withdrawal_of_interest":
        if ctx.is_client:
            actions.append({"type": "escalate_withdrawal"})
            notes.append("This is a buyer: cancellation or refund is a decision for authorised staff.")
        else:
            actions.append({"type": "close_inquiry"})
    else:
        actions.append({"type": "staff_review"})
        issues += 1
    return actions, notes, round(max(0.0, min(1.0, conf)), 2), issues
