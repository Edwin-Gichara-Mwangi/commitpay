# Security and data protection

| Control | How |
|---|---|
| Authentication | bcrypt password hashes; 10-character minimum; 5 failed logins lock the account 15 minutes; signed, HTTP-only session cookie (Secure when served over HTTPS), 12-hour lifetime |
| Role-based access | viewer (read only) · staff (daily work) · admin (settings, projects, disputes, users, refunds) · owner (erasure, Daraja, callback secrets). Enforced server-side with `require(role)` |
| Tenant isolation | every query filtered by the user's `business_id`; `owned()` returns 404 for other businesses' records; covered by `test_multi_tenant_isolation` |
| Encryption at rest | phone, email and ID number encrypted with Fernet (`DATA_ENCRYPTION_KEY`); searchable via keyed HMAC hashes |
| Payment callbacks | per-business secret token in the URL, optional Safaricom IP allow-list, shortcode check, idempotent on TransID |
| Messaging callbacks | Meta `X-Hub-Signature-256` HMAC verified with the app secret; verify-token handshake |
| Web | CSRF token on every form, same-site cookies, X-Frame-Options DENY, nosniff, no open redirects after login |
| Audit trail | `audit_log` records who changed what (payments, allocations, sales, consent, AI decisions, settings, logins) |
| AI boundary | AI output is stored as a proposal; financial records change only through deterministic rules after staff confirm |
| Consent | `consent_records` history (given / withdrawn / restored with source and wording); no automated message without consent |
| Data subject rights | export all data held on a customer (JSON); erasure anonymises personal data while keeping payment records required for accounting |
| Hardship evidence | private 32-byte upload tokens with expiry and a 10-file cap; content-type checked by file signature; encrypted at rest; admin-only viewing with every view audited; `no-store` and restrictive CSP on downloads; deleted after the retention period |
| AI autonomy | off by default per category; only low-risk, reversible actions are eligible; gated on measured precision, sample size, confidence and the absence of issues; hold-out sampling; every automatic action is listed and can be undone |
| SMS webhooks | per-business secret token in the URL; idempotent on the provider message id |
| Opt-out review | off by default, owner-only switch; decisions other than *uphold* require a recorded basis; audited |
| Payment prompts & links | per-request secret callback URL; checkout ID must match; idempotent on the M-Pesa receipt; Safaricom-number and KES 1–250,000 checks; payment links are random 24-byte tokens with expiry and a rate limit; pages are `no-store` and `noindex` |
| Sign-up | honeypot field, unique email and Paybill checks, 10-character passwords; trial limits on messages and users |
| Reports | CSV exports neutralise spreadsheet formulas and are audited |
| Backups & retention | `app.cli backup` (30 rotations) and `app.cli retention` |
