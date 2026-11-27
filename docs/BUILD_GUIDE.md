# Build guide — step by step

This is the order the system was built in. Each step is usable and tested before the next one starts.

```
              ┌──────────────── Web admin interface (FastAPI + Jinja) ───────────────┐
              │ Today · Inbox · Inquiries · Clients · Payments · Projects · Reports   │
              └───────────────┬──────────────────────────────┬───────────────────────┘
                              │                              │
   Safaricom Daraja ──► M-Pesa module ──► Core application ◄── AI engine (rules / Claude)
   (validation,           (mpesa.py,       (accounts, customers,     proposes only
    confirmation)          payments.py)     inbox, schedule)              │
                                                │                         ▼
   Meta WhatsApp  ◄──► WhatsApp module ◄── Automation engine ──► staff confirm / correct
   Cloud API            (whatsapp.py)       (automation.py: reminders,
                                             commitment checks, follow-ups)
                                                │
                                  Relational database (multi-business)
```

## Step 1 — Configuration, database, data model
`app/config.py`, `app/db.py`, `app/models.py`, `app/security.py`

* Every business-owned table has `business_id`, so many businesses share one database without seeing each other's data.
* Money is `Numeric(14,2)` / `Decimal` — never floats — so "KES 24,900 of KES 24,900" compares exactly.
* Phone, email and ID number are encrypted (Fernet) with a keyed hash beside them for duplicate search.

## Step 2 — Business rules for money
`services/schedule.py`, `services/accounts.py`

* Schedule: deposit on the start date, the balance split into equal monthly instalments; rounding goes on the last one.
* Payments are applied to instalments oldest-first ("waterfall"), giving arrears, days overdue and the next amount due.
* Status: `cleared` only when paid = price; `overpaid` alerts the administrator; `below_min_deposit`, `partial`, `unpaid` otherwise.
* Clearing cancels all remaining reminders.

## Step 3 — Customers, inquiries, conversion
`services/customers.py`

* `find_matches` checks phone / email / ID (strong) and name (weak) — used live while staff type.
* A new inquiry from an existing client is attached to their record and flagged `is_existing_client`; the admin is alerted.
* "Ready to pay" raises a Priority 1 alert.
* On the first recorded payment the inquiry closes as `converted` and links to the sale, and prospect follow-ups stop.

## Step 4 — Payments and M-Pesa C2B
`services/payments.py`, `services/mpesa.py`, `routes/webhooks.py`

* Validation URL rejects unknown account references (`C2B00012`) before money moves.
* Confirmation URL is idempotent on `TransID` (Safaricom retries), matches on the account reference (case and
  dashes ignored), recalculates the account, and fulfils commitments the payment satisfies.
* Anything unmatched goes to the queue for staff to allocate. Phone numbers are not used: Daraja masks them.
* Callback URLs contain a per-business secret and avoid the words Daraja forbids ("mpesa", "safaricom").

## Step 5 — WhatsApp module
`services/whatsapp.py`

* Pre-approved templates (`TEMPLATES`) for reminders, statements, receipts and prospect follow-ups; each is tagged
  utility or marketing for cost reporting.
* `policy_check` gates every automated message: consent, stop request, reply under review, quiet hours in the
  customer's own time zone (many buyers live abroad), daily/weekly caps, preferred hour.
* Free-form replies only inside the 24-hour window. Inbound webhook verifies Meta's `X-Hub-Signature-256`.
* Without a token, sends are recorded as `simulated`.

## Step 6 — AI engine
`services/ai.py`

* Two engines with one output shape: a deterministic `RuleEngine` (English/Swahili/Sheng patterns, amount and
  date parsing) and `ClaudeEngine` (Claude with a strict JSON schema; falls back to rules on any error).
* `validate` applies deterministic rules after the AI: computes "the rest" from the real balance, rejects past or
  far-future dates, flags amounts above the balance, and lowers confidence for each problem.
* The engine never touches the database.

## Step 7 — Inbox and human-in-the-loop decisions
`services/inbox.py`

* Inbound reply → reminders paused → AI proposal stored with category, confidence, supporting text, checks.
* Immediate safety actions only: a stop request halts automated messages (consent withdrawal recorded, P1 alert);
  a prospect ready to pay raises P1; hardship words alert the administrator.
* Staff **Confirm** (one click), **Correct** (category / amounts / dates) or **Dismiss**. Only then do commitments,
  dispute flags or escalations get written. The final staff label is kept for measuring AI accuracy.

## Step 8 — Automation engine
`services/automation.py`

* Reminders are planned per instalment at the configured offsets (default −3, 0, +3, +7 days).
* Each tick: check commitments (fulfilled / missed + alert), send due reminders (at most one per customer, most urgent
  first, skipping paid, disputed, stale or blocked ones), and send capped prospect follow-ups.
* Runs on a background thread in the web process, or `python -m app.cli tick` from cron.

## Step 9 — Daily list, dashboard, statements, reports
`services/priority.py`, `services/reports.py`, `services/statements.py`

## Step 10 — Functional tests
`tests/test_scenarios.py` covers every scenario named in the abstract's evaluation section.

## Step 11 — Web interface, security
`app/main.py`, `app/web.py`, `app/routes/*`, `app/templates/*` — sessions, CSRF tokens, login lockout, roles
(viewer < staff < admin < owner), audit log, data export / erasure.

## Step 12 — Evaluation tooling
* `scripts/evaluate_ai.py` — accuracy, precision, recall, F1 and confusion matrix on a labelled CSV.
  The bundled `data/labelled_messages.csv` is a small **synthetic** set written while building the rules, so its
  near-perfect score is optimistic. Replace it with real, anonymised pilot messages labelled by two people.
* *Reports* — live pilot metrics for any date range (on-time follow-up, commitment fulfilment, collection rate,
  auto-match share, messaging cost per shilling collected, manual messages) plus the AI confusion matrix built
  from staff decisions.

## Phase 2 — built

### Step 13 — Schema upgrade
`app/migrate.py` creates new tables and adds missing columns on start, so a Phase 1 database upgrades in place.
Payments that existed before the upgrade are marked so receipts are not sent for them.

### Step 14 — Remaining AI categories
`services/ai.py` now has ten categories. Precedence: stop → hardship → dispute → complaint → withdrawal →
already paid → extension → tentative / firm commitment → unclear.

| Category | What confirming does |
|---|---|
| tentative_commitment | records commitments flagged *tentative*; a miss is a Priority 3 alert, not 2 |
| hardship | Priority 1 alert on receipt; opens a hardship case, holds reminders, sends a secure upload link |
| complaint | logs a complaint (assign, resolve with a recorded resolution); payment follow-up continues |
| withdrawal_of_interest | prospect: closes the inquiry and stops follow-ups. Buyer: Priority 1 alert only, because cancellation or refund is a staff decision |

`validate` now also returns an *issues* count (missing dates, past dates, amounts above the balance…).

### Step 15 — Confidence-based autonomy
`services/autonomy.py`. For each *eligible* category (firm and tentative commitments, already-paid checks,
stop confirmations, prospect withdrawals) an administrator can allow automatic action. It happens only when the
engine's measured precision (agreement with staff decisions over 180 days, at least *N* decisions) meets the
threshold, the reply's confidence meets the minimum, the checks found no issues, and the reply was not drawn into
the hold-out sample (default 10%) that keeps staff labelling. Automatic actions record what they created
(`AIProposal.applied`), are listed for spot-checking, and *Wrong — undo* cancels them and returns the reply to the
queue; undone actions count against the measured precision. Extensions, hardship, disputes, complaints, buyer
withdrawals and unclear replies always need a person.

### Step 16 — Hardship evidence
`services/cases.py`, `routes/cases.py`. A case holds reminders (`Customer.hardship_hold`). The customer gets a
private link (32-byte token, expires after *n* days, max 10 files of up to 10 MB). Files are checked by content
(PDF/JPEG/PNG only), encrypted with the data key, stored outside the web root, and readable only by admins, with
every view audited. Photos/documents sent on WhatsApp are attached to an open case automatically. An
administrator approves (optionally with dated arrangement payments, checked like commitments), declines, or
closes; the hold is released. Evidence files are deleted a set number of days after the decision.

### Step 17 — SMS fallback
`services/sms.py` + `whatsapp.send_template`. Customers can prefer SMS. If WhatsApp refuses a message immediately,
or Meta later reports it failed, the same text goes by SMS once (never after a policy block). Inbound SMS and
delivery reports arrive at `/webhooks/sms/<token>`; staff can reply by SMS at any time.

### Step 18 — Opt-out review workflow
Off by default; only the owner can switch it on, after legal review. When on, every stop request also opens a
review. Messaging stays halted unless an administrator records a decision with its basis: *uphold*, *essential
only* (payment receipts and requested statements, never reminders or follow-ups), or *consent restored* (with the
customer's opt-in evidence).

### Step 19 — Receipts, tests, evaluation
`automation.send_receipts` confirms each posted payment. `tests/test_phase2.py` and `tests/test_web.py` cover every
Phase 2 path. The labelled set now has 80 messages across the ten categories. It is still synthetic, so treat its
score as a smoke test only.

## Later phases — built

### Step 20 — Payment prompts and payment links
`services/stk.py`. Staff send an M-Pesa prompt (STK push) from an account; the customer enters their PIN and the
callback posts the payment through `payments.record_payment`, keyed on the M-Pesa receipt, so a payment that also
arrives through the C2B confirmation is never counted twice. Prompts only reach Safaricom numbers, so buyers abroad
get a private payment link (`/pay/<token>`, 30 days) that a relative in Kenya can use; the link page is rate-limited
to three waiting prompts per 10 minutes. Optionally a prompt goes out on the day a customer promised to pay. Each
prompt's callback URL carries its own secret.

### Step 21 — Advanced reporting
`services/reports.py`, `services/charts.py`. Collections against amounts due for 12 months, arrears aging buckets
(1–30, 31–60, 61–90, 90+ days) overall and by project, project performance, team activity (decisions, AI
corrections, median hours to decide, messages, allocations) and messaging volume/cost. Charts are server-rendered SVG
using a colour-blind-validated palette with separate dark-mode colours; every chart is followed by its data table, and
every table downloads as CSV (with spreadsheet-formula injection neutralised).

### Step 22 — Self-service onboarding
`/signup` creates a business and owner, records the industry and starts a 30-day trial; a set-up checklist on
*Today* walks through project, items, plans, Paybill, WhatsApp number, first customer and team.

### Step 23 — Subscription billing
`services/billing.py`. Plans include a monthly message allowance (WhatsApp + SMS, the cost driver) and a user limit;
overage is billed per message. Periods are invoiced in arrears with 14-day terms; invoices are paid by M-Pesa prompt
to the platform's Paybill or marked paid by the operator. If an invoice is more than 7 days overdue, or a trial ends
without a plan, automated reminders pause — receipts and staff replies continue and no data is locked. Autonomy is
a plan feature. The operator's *Platform* page shows every business, usage, standing, unpaid totals and MRR.

### Step 24 — Other industries
`services/industries.py`. The model stays the same; the vocabulary (Project/Plot, Product range/Order, Client
project/Job, System package/Installation) changes on screen and in customer messages, and each industry has standard
plans, including milestone plans (`schedule.build_milestones`) and deposits as a percentage of price.

### Still for the operator to decide
* Real plan prices (from the interviews with 10–15 target firms) and VAT handling.
* Email delivery for password resets and sign-up verification (no email provider is wired in yet; owners reset staff passwords from *Users*).
