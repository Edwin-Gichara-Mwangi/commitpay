# Deployment

## 1. Server
* Any Linux host with Python 3.11+ (or Docker). Put it behind HTTPS (Caddy / Nginx + Let's Encrypt) —
  Daraja and Meta only call HTTPS URLs.
* Use PostgreSQL in production: `docker compose up -d` with `POSTGRES_PASSWORD` set, or set
  `DATABASE_URL=postgresql+psycopg://user:pass@host/db` and `pip install "psycopg[binary]"`.
* Copy `.env.example` to `.env`, and set at least `SECRET_KEY`, `DATA_ENCRYPTION_KEY`, `PUBLIC_BASE_URL`.
  **Keep `DATA_ENCRYPTION_KEY` safe and backed up separately — without it encrypted phone numbers cannot be read.**
* Run one web process with the in-process scheduler, or set `SCHEDULER_INTERVAL_SECONDS=0` and run
  `python -m app.cli tick` from cron every minute when you run several web workers.

## 2. M-Pesa Daraja (C2B)
1. Create an app on developer.safaricom.co.ke; test with sandbox shortcode 600xxx.
2. Ask Safaricom to enable **External Validation** on the Paybill (otherwise the validation URL is never called
   and mistyped references go to the unmatched queue instead of being rejected).
3. Set `MPESA_CONSUMER_KEY`, `MPESA_CONSUMER_SECRET`, `MPESA_ENV`, and the Paybill in *Admin → Settings*.
4. *Admin → Settings → Register URLs with Daraja*.
5. Optionally restrict callbacks to Safaricom's published IPs with `MPESA_ALLOWED_IPS`.
6. Go live through the Daraja portal, then switch `MPESA_ENV=production` (this also disables the simulator).

## 3. WhatsApp Business Platform
1. Create a Meta app with WhatsApp, add and verify the business phone number.
2. Submit every template in `app/services/whatsapp.py → TEMPLATES` (including `payment_received` and
   `hardship_evidence_request`) with the exact body text
   (`inquiry_followup` as *Marketing*, the rest as *Utility*), language `en`.
3. Webhook URL `https://<host>/webhooks/whatsapp`, verify token = `WHATSAPP_VERIFY_TOKEN`, subscribe to `messages`.
4. Set `WHATSAPP_TOKEN` (system-user permanent token), `WHATSAPP_APP_SECRET` (enables signature checks — required in
   production), and the phone number ID in *Admin → Settings*.
5. Update per-message prices in *Admin → Settings* so cost reports are accurate.

## 3b. M-Pesa prompts (STK push)
Ask Safaricom for Lipa na M-Pesa Online on the Paybill and set `MPESA_PASSKEY`. Callbacks arrive at
`https://<host>/payments-api/stk/<per-request token>`; nothing needs registering. To bill subscriptions by M-Pesa,
set `PLATFORM_PAYBILL` and `PLATFORM_PASSKEY` for the operator's own Paybill.

## 3c. Sign-up and billing
`ALLOW_SIGNUP=false` turns off public sign-up. Set `PLATFORM_ADMIN_EMAILS` for the operator's staff. Set real plan
prices in `app/services/billing.py → PLANS`. Billing runs inside the automation tick.

## 4. SMS fallback (Africa's Talking)
1. Create an Africa's Talking account, an API key and (optionally) a registered sender ID.
2. Set `AT_USERNAME`, `AT_API_KEY`, `AT_SENDER_ID`, `AT_ENV=production`.
3. In the Africa's Talking dashboard set the incoming-messages callback to `https://<host>/webhooks/sms/<token>` and the
   delivery-reports callback to `.../delivery` (both URLs are shown in *Admin → Settings*).
4. Set the per-SMS price in *Admin → Settings* for cost reports.

## 5. Hardship evidence storage
Evidence is written encrypted to `EVIDENCE_DIR` (default `data/evidence`). Put it on persistent storage, include it in
backups, and keep `DATA_ENCRYPTION_KEY` — without it the files cannot be decrypted. `python -m app.cli retention`
deletes evidence once the retention period after a decision has passed.

## 6. AI
Set `ANTHROPIC_API_KEY`. The model defaults to `claude-opus-5-5` (`AI_MODEL` overrides it). Requests use
server-side refusal fallbacks and a strict JSON schema; any error falls back to the rule engine.
Measure with `python scripts/evaluate_ai.py <labelled.csv> --claude` before relying on it (this makes paid API calls).

## 7. Operations
```bash
python -m app.cli backup /var/backups/commitpay
```
Daily (SQLite; keeps 30). For PostgreSQL use `pg_dump` nightly and copy off-site.
```bash
python -m app.cli retention
```
Weekly: erases message bodies older than the retention period for closed accounts and inactive prospects.

## 8. Legal
Register the operating business with the Office of the Data Protection Commissioner, publish a privacy notice
matching the consent wording in `services/customers.py → CONSENT_WORDING`, and have the opt-out handling reviewed
before the owner switches on the opt-out review workflow (*Admin → Settings*). Hardship evidence is likely to be
sensitive personal data (health); confirm the lawful basis and retention period with your adviser.
