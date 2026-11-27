# CommitPay — Customer Commitment & Payment Follow-up System

![tests](../../actions/workflows/tests.yml/badge.svg)

A working implementation of the MVP described in *Customer Follow-Up System — Abstract (Revised 2)*:
tracking land/plot buyers from first inquiry to final payment, interpreting WhatsApp replies with AI,
turning promises into dated commitments, matching M-Pesa payments automatically, and making sure every
commitment is followed up — with staff confirming every AI proposal.

## Try it in your browser

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/Edwin-Gichara-Mwangi/commitpay?quickstart=1)

Click the button, then **Create codespace**. After 2–3 minutes the app opens in a new tab (if it doesn't, open the
**Ports** tab and click the globe next to port 8000). Log in as **admin@demo.co.ke / demo-password**.
Stop the codespace from https://github.com/codespaces when you're done so it doesn't use your free hours.

## Quick start (on your own computer)

```bash
pip install -r requirements.txt
```

```bash
python -m app.cli seed-demo
```

```bash
uvicorn app.main:app --reload
```

Open http://localhost:8000 and log in as **admin@demo.co.ke / demo-password** (or `staff@demo.co.ke`;
`owner@mti.demo` shows a second business, a furniture maker, in the same database). The demo admin is also a
platform administrator. New businesses can sign up at `/signup` and start a 30-day trial.

No external accounts are needed to try it: WhatsApp messages are recorded as *simulated*, the AI uses
the built-in rule engine, and **Admin → Simulator** lets you send test M-Pesa payments and WhatsApp
replies through the same code paths as the real callbacks. Add keys in `.env` (see `.env.example`) to
switch on real WhatsApp, Daraja and Claude.

```bash
python -m pytest -q
```

## What the MVP covers (abstract → where it lives)

| Requirement | Implementation |
|---|---|
| Projects, plots, payment plans (price, minimum deposit, length) | `models.py` (`Project`, `Plot`, `PaymentPlan`), *Projects* screen |
| Automatic instalment schedule per sale | `services/schedule.py`, `accounts.create_sale` |
| Inquiry section / client section | *Inquiries* (prospects, existing clients, closed) and *Clients* screens |
| Priority 1 notification when a prospect is ready to pay | `customers.mark_ready_to_pay`; also raised from WhatsApp replies (`inbox.interpret`) |
| Conversion closes the inquiry and links history on first payment | `customers.handle_first_payment` |
| Fully paid / partially paid / below minimum deposit / overpaid | `accounts.summarize` |
| Existing client detected while typing; inquiry linked, not duplicated | `/api/customers/lookup`, `customers.find_matches`, `open_inquiry` |
| Short unique account reference per buyer and plot | `accounts.generate_account_ref` (e.g. `KTG12P5`) |
| Daraja C2B validation rejects unknown references | `services/mpesa.validate` → `C2B00012` |
| Confirmation posts payment, recalculates balance and arrears | `mpesa.confirm` → `payments.record_payment` |
| Unmatched-payments queue; matching by reference, not phone | *Payments → Unmatched queue*, `payments.allocate_unmatched` |
| Cleared only when paid = due (KES 24,900 of 24,900); partial shows remainder (KES 9,900); overpaid alerts admin | `accounts.verify_clearance`, `accounts.refresh_status` |
| WhatsApp two-way: templates out, replies into a shared inbox | `services/whatsapp.py`, `/webhooks/whatsapp`, *Inbox* |
| Reminders before / on / after due dates (configurable) | `automation.plan_reminders_for_sale`, *Admin → Settings* |
| Sequence pauses when the customer replies | `inbox.receive` sets `reminders_paused`; resumes after the decision |
| Frequency limits, quiet hours (customer's own time zone), preferences | `whatsapp.policy_check` |
| Cap on follow-up attempts per inquiry (marketing-priced) | `automation.inquiry_followups`, `max_followups_per_inquiry` |
| Consent recorded at capture (Data Protection Act, 2019) | `ConsentRecord`, consent box on the inquiry form |
| AI: six categories, amounts/dates extracted, confidence + supporting text | `services/ai.py` (`RuleEngine`, `ClaudeEngine`) |
| "50,000 on Friday and the rest end of next month" → two commitments | `ai.validate` computes the remainder deterministically |
| Staff confirm or correct with a single action before records change | *Inbox → Review*, `inbox.decide` |
| "Already paid" checked against M-Pesa records | `inbox.verify_paid_claim` |
| Missed commitment alerts | `automation.check_commitments` |
| Stop request halts automated messaging immediately, admin alerted | `inbox.interpret` |
| AI never modifies financial records | AI output only creates `AIProposal` rows; all changes go through `inbox._apply` after staff confirm |
| Daily prioritised list | *Today* screen, `services/priority.py` |
| Dashboard and commitment history | *Dashboard*, customer page |
| Buyer statement on WhatsApp or PDF | `services/statements.py` |
| Multi-business database | `business_id` on every table; every query is scoped |
| Security: auth, RBAC, encryption, signed callbacks, audit, backups, retention | see `docs/SECURITY.md` |
| Evaluation: functional tests, AI metrics, pilot metrics | `tests/`, `scripts/evaluate_ai.py`, *Reports* |

### Phase 2

| Requirement | Implementation |
|---|---|
| Remaining AI categories: tentative commitments, Priority 1 hardship claims, withdrawal of interest, separate complaint handling | `services/ai.py` (10 categories), `inbox._apply` |
| Act without confirmation only where measured accuracy meets an agreed threshold | `services/autonomy.py`, *Admin → AI autonomy*; spot-check and undo in the Inbox |
| Hardship claims to the administrator, with secure evidence upload | `services/cases.py`, *Cases → Hardship*, public `/evidence/<token>` page; files encrypted at rest |
| SMS as a fallback channel | `services/sms.py` (Africa's Talking); `whatsapp.send_template` falls back on failure; SMS inbox and replies |
| Opt-out review workflow (switched off until legal review) | `cases.decide_optout`, *Cases → Opt-out reviews*; owner-only switch in Settings |
| Payment receipts | `automation.send_receipts` |

### Later phases

| Requirement | Implementation |
|---|---|
| Payment links sent to customers' phones | M-Pesa STK push prompts (`services/stk.py`) from an account, a private `/pay/<token>` page anyone in Kenya can use to pay for a buyer abroad, and optionally a prompt on the day a customer promised to pay |
| Advanced reporting | *Reports*: collections vs due (12 months), arrears aging by days overdue and by project, project performance, team activity, messaging volume and cost; every table downloads as CSV |
| Self-service onboarding | `/signup` with industry choice, 30-day trial, set-up checklist on *Today*, standard plans per industry |
| Monthly subscription with a messaging allowance | `services/billing.py`: Starter / Growth / Pro plans, usage metering, monthly invoices with overage, M-Pesa payment of invoices, automated reminders pause if an invoice is overdue; *Platform* page for the operator (businesses, MRR, invoices) |
| Adaptation to further industries | `services/industries.py`: land, custom furniture, interior fit-out, solar and other — on-screen and message vocabulary, milestone payment plans (e.g. 60% on order / 40% on delivery), deposit percentages |

Existing databases upgrade automatically on start (`app/migrate.py`). Plan prices are placeholders to be set
from the pricing interviews with target firms.

## Documentation

* `docs/BUILD_GUIDE.md` — how the system was built, step by step (Phase 1 and Phase 2), and how the parts fit together
* `docs/DEPLOYMENT.md` — going live: PostgreSQL, HTTPS, Daraja, WhatsApp templates, cron, backups
* `docs/SECURITY.md` — data protection and security controls

## Project layout

```
app/
  main.py, web.py, config.py, db.py, migrate.py, models.py, security.py, cli.py
  services/   accounts · schedule · customers · payments · mpesa · stk · whatsapp · sms · ai · autonomy
              inbox · cases · automation · priority · reports · charts · statements · billing · industries
  routes/     auth · core · sales · inbox · cases · admin · later · webhooks
  templates/  server-rendered pages (Jinja)
tests/        functional, phase 2, later-phase and end-to-end HTTP tests
scripts/      evaluate_ai.py (accuracy, precision, recall, F1, confusion matrix)
data/         labelled_messages.csv (synthetic starter set)
docs/         BUILD_GUIDE.md · DEPLOYMENT.md · SECURITY.md
```
