---
name: omv-ha-mail
description: >-
  Send and manage email through the self-hosted Cloudless mail stack on
  omv-ha (postfix relay via Resend + dovecot IMAP). Use when sending
  transactional email, checking mail logs, verifying mailbox auth,
  testing SMTP connectivity, or sending emails with attachments from
  the cloudless.gr domain.
allowed-tools:
  - read
  - exec
  - grep
  - glob
  - write
  - edit
triggers:
  - user
  - model
---

# omv-ha Self-Hosted Mail

Send and manage email through the Cloudless self-hosted mail stack on
`omv-ha` (Pi 4, 192.168.1.130 / 100.95.117.84 via Tailscale).

## Architecture

```
Sender (this machine / container)
  → omv-ha postfix :587 (SASL auth, STARTTLS)
  → smtp.resend.com:587 (Resend relay)
  → recipient MX

Inbound:
  Cloudflare Email Routing → mail-ingest Worker → omv-ha dovecot LMTP
  → Maildir /var/mail/vhosts/cloudless.gr/tbaltzakis/
```

- **postfix**: relay-only via `smtp.resend.com:587`, no direct port 25
  (Starlink CGNAT blocks it). Submission on :587 requires SASL auth.
- **dovecot**: virtual Maildir mailbox, IMAP + LMTP. Mailbox:
  `tbaltzakis@cloudless.gr`.
- **Resend**: outbound relay. `cloudless.gr` is a verified Resend domain.
  The Resend API key is stored in `/etc/postfix/sasl_passwd` on omv-ha
  (not in any repo env file).
- **No port 25**: omv-ha is behind Starlink CGNAT; port 25 is blocked.
  All outbound goes through Resend.
- **Inbound spam/phishing protection**: the Cloudflare `mail-ingest` Worker
  scores every message (SPF/DKIM/DMARC stamps, DNSBL via DoH, header hygiene,
  spam subject terms) — score ≥ `SPAM_REJECT_AT` (9) is SMTP-rejected,
  ≥ `SPAM_TAG_AT` (4) gets `X-Spam-Flag: YES` prepended and the default Sieve
  files it into `Junk`. Source: `cloudless.gr/workers/mail-ingest/`.
- **Sieve caveat (fixed 2026-10-07)**: ingest delivers via `dovecot-lda`
  (protocol `lda`), NOT LMTP — Sieve must be enabled in
  `/etc/dovecot/conf.d/15-lda.conf` (`mail_plugins { sieve = yes }`), not just
  `20-lmtp.conf`. Before the fix the default script never ran on ingested mail.
  `install-mail-ingest.py` now enables it + installs `default.sieve`.
- **Rspamd is disabled** on OMV-HA because its startup saturates the 1 GB Pi.
  Keep the lightweight Worker + Sieve path unless the mailbox host is upgraded.
- **Address aliases** — `/etc/postfix/virtual` maps advertised addresses to
  the shared mailbox (then `postmap /etc/postfix/virtual`):
  `support@`, `billing@`, `privacy@`, `hello@`, `postmaster@`, `abuse@`,
  `slack@`, `root@`, `proposals@` → all deliver into `tbaltzakis@cloudless.gr`.
  Inbound `@cloudless.gr` mail also lands there via the CF catch-all, so
  aliases work for both locally-originated and internet mail.
- **No sender-login restriction** — postfix has no `smtpd_sender_login_maps`,
  so the `tbaltzakis@` SASL credential can send with any `@cloudless.gr`
  From address. Resend domain-verifies `cloudless.gr`, so any local part
  sends cleanly. This is what makes `proposals@cloudless.gr` (the agency
  proposal sender, `PROPOSAL_FROM_ADDR` in `funnel_email.py`) work.
- **Sent-folder archive (2026-12-06)** — `send_email()` in
  `app/services/email_digest.py` fires a best-effort copy to the `SMTP_USER`
  Maildir for every send with ≥1 external recipient, carrying
  `X-Cloudless-Sent-Archive: 1` + `X-Cloudless-Original-To`. The active
  personal Sieve (`~/.dovecot.sieve` → `sieve/heartbeat.sieve`) files it
  into `Sent`. Internal `@cloudless.gr` mail skips archiving. Archive
  failure never breaks a send. Verify with `scripts/read-sent.py`.

## Connection details

| Parameter | Value |
|-----------|-------|
| SMTP host | `192.168.1.130` (LAN) or `100.95.117.84` (Tailscale) |
| SMTP port | `587` (submission, STARTTLS) |
| IMAP host | `192.168.1.130` (LAN) or `100.95.117.84` (Tailscale) |
| IMAP port | `993` (IMAPS) |
| Auth | SASL PLAIN/LOGIN via dovecot |
| Username | `tbaltzakis@cloudless.gr` |
| Password | mailbox password (set during `setup-mail-server.py`) |
| From | `tbaltzakis@cloudless.gr` |
| Relay | `smtp.resend.com:587` |
| Trusted networks | `127.0.0.0/8`, `100.64.0.0/10` (Tailscale), `192.168.1.0/24` (LAN) |

## Security

- **Never** store the mailbox password or Resend API key in repo files,
  env files, or documentation. The password is set during
  `setup-mail-server.py` and stored in `/etc/dovecot/users` on omv-ha.
- **Never** print credentials in logs or tool output.
- The Resend API key lives in `/etc/postfix/sasl_passwd` on omv-ha only.
- SMTP submission requires STARTTLS + SASL auth — no open relay.

## Sending email

### Quick send (Python SMTP)

```python
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

msg = MIMEMultipart()
msg['From'] = 'tbaltzakis@cloudless.gr'
msg['To'] = 'recipient@example.com'
msg['Subject'] = 'Subject here'
msg.attach(MIMEText('Body text here', 'plain'))

server = smtplib.SMTP('192.168.1.130', 587, timeout=30)
server.starttls()
server.login('tbaltzakis@cloudless.gr', 'MAILBOX_PASSWORD')
server.sendmail('tbaltzakis@cloudless.gr', 'recipient@example.com', msg.as_string())
server.quit()
```

### Send with attachment

See `scripts/send-mail.py` — accepts subject, body, recipient, and
optional file attachment path.

### Send via skill script

```bash
# Simple email
.devin/skills/omv-ha-mail/scripts/send-mail.py \
  --to "recipient@example.com" \
  --subject "Subject" \
  --body "Body text"

# Email with attachment
.devin/skills/omv-ha-mail/scripts/send-mail.py \
  --to "recipient@example.com" \
  --subject "Subject" \
  --body "Body text" \
  --attach "/path/to/file.pdf"
```

## Tool scripts

```bash
# Send email (with optional attachment)
.devin/skills/omv-ha-mail/scripts/send-mail.py

# Test SMTP connectivity to omv-ha
.devin/skills/omv-ha-mail/scripts/test-smtp.py

# Check mailbox auth (verify credentials work)
.devin/skills/omv-ha-mail/scripts/check-mailbox.py

# Check mail queue on omv-ha (requires SSH access)
.devin/skills/omv-ha-mail/scripts/mail-queue.py

# Read inbox via IMAP (list recent messages)
.devin/skills/omv-ha-mail/scripts/read-inbox.py

# Read Sent folder (sent-archive verification)
.devin/skills/omv-ha-mail/scripts/read-sent.py
```

## Setup references

- Mail server install: `cloudless.gr/infrastructure/omv-ha/setup-mail-server.py`
- Submission enable: `cloudless.gr/infrastructure/omv-ha/enable-mail-submission.py`
- Inbound routing: `cloudless.gr/infrastructure/omv-ha/mail-ingest/`
- Architecture doc: `cloudless.gr/docs/MAIL-SERVER-SETUP.md`

## omv (k3s Pi) system mail → cloudless mailbox

The omv host's own postfix (apticron/anacron/apt-listchanges mail) forwards to
`tbaltzakis@cloudless.gr` via omv-ha. Routing lives in three places — all must agree
or a regen reverts it:

- `/etc/aliases` (`root:` line, then `newaliases`)
- `/etc/postfix/recipient_canonical` (OMV notification rewrite, then `postmap`)
- `/etc/openmediavault/config.xml` `<primaryemail>` — durable source OMV regenerates maps from

Manage it with the `omv-mail-alias` workflow in `cloudless.gr` (runs on the omv
self-hosted runner): `gh workflow run omv-mail-alias.yml -f apply=true` — run once
with no inputs to dump current state without changing anything.

## Limitations

- No SSH key is set up from this machine to omv-ha by default. Scripts
  that require SSH (`mail-queue.py`) will prompt for password or use
  an existing key if configured.
- Port 25 is blocked (Starlink CGNAT) — all outbound goes via Resend.
- The mailbox password must be provided by the user or read from a
  secure source. It is not stored in any repo or env file.
- Resend free tier has a sending limit (3,000 emails/month, 100/day).
