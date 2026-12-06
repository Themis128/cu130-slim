"""Email delivery for SocialAuto digests.

No Cloudflare Email Sending (paid). No AWS SES.

Providers:
  smtp (preferred, free) — Resend SMTP relay already used by omv-ha mail
    (smtp.resend.com:587). Delivers to tbaltzakis@cloudless.gr via CF Email
    Routing → mail-ingest → dovecot, so the dedicated mail client sees it.

  local — host Postfix via Docker gateway :25 (often lands in WSL
    /var/mail only; not the omv-ha mailbox).

  cloudflare — requires paid Workers Email Sending; keep unused.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from app.core.config import get_settings
from app.core.log_sanitize import sanitize_log_text

if TYPE_CHECKING:
    from app.services.slack_digest import DigestReport

logger = logging.getLogger(__name__)


def _sanitize_log_text(text: str, max_len: int = 400) -> str:
    """Strip newlines/control chars from user-derived text before logging."""
    cleaned = text.replace("\n", "\\n").replace("\r", "\\r")
    cleaned = "".join(c for c in cleaned if c == "\t" or ord(c) >= 0x20)
    return cleaned[:max_len]


CF_EMAIL_SEND_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send"
CF_SMTP_HOST = "smtp.mx.cloudflare.net"
CF_SMTP_PORT = 465


def _email_api_token(settings) -> str:
    return (getattr(settings, "CLOUDFLARE_EMAIL_API_TOKEN", "") or "").strip() or (getattr(settings, "CLOUDFLARE_API_TOKEN", "") or "").strip()


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def digest_email_subject(report: DigestReport) -> str:
    """Human-friendly subjects — lead with the answer, not the alarm."""
    errors = sum(1 for i in report.issues if i.severity == "error")
    warnings = sum(1 for i in report.issues if i.severity == "warning")
    day = report.generated_at.strftime("%a %d %b")
    if errors:
        return f"🔴 {errors} thing{'s' if errors > 1 else ''} to fix — your SocialAuto daily ({day})"
    if warnings:
        return f"🟡 {warnings} thing{'s' if warnings > 1 else ''} to check — your SocialAuto daily ({day})"
    return f"🟢 All clear — your SocialAuto daily ({day})"


def _summary_line(report: DigestReport) -> str:
    """One plain-English sentence for the top of the email."""
    o = report.overview
    errors = sum(1 for i in report.issues if i.severity == "error")
    warnings = sum(1 for i in report.issues if i.severity == "warning")
    published = o.get("published_posts", 0)
    imp = report.impressions_24h
    eng = report.engagement_24h
    if errors:
        lead = f"Heads up — {errors} item{'s' if errors > 1 else ''} need{'s' if errors == 1 else ''} your attention today."
    elif warnings:
        lead = f"Mostly good news — {warnings} thing{'s' if warnings > 1 else ''} worth a quick look."
    else:
        lead = "Everything ran smoothly yesterday."
    return f"{lead} You published {published} post{'s' if published != 1 else ''} and reached {imp:,} impressions ({eng:,} engagements)."


def digest_to_plaintext(report: DigestReport) -> str:
    md = report.to_slack_markdown()
    body = md.replace("*", "").replace("🟢", "").replace("❌", "[NEEDS FIXING]").replace("⚠️", "[WORTH A LOOK]")
    return _summary_line(report) + "\n\n" + body


def digest_to_html(report: DigestReport) -> str:
    o = report.overview
    errors = [i for i in report.issues if i.severity == "error"]
    warnings = [i for i in report.issues if i.severity == "warning"]

    rows = "".join(
        f"<tr><td>{_html_escape(k)}</td><td><strong>{_html_escape(str(v))}</strong></td></tr>"
        for k, v in {
            "Posts total": o.get("total_posts", 0),
            "Published yesterday": o.get("published_posts", 0),
            "Scheduled": o.get("scheduled_posts", 0),
            "In drafts": o.get("draft_posts", 0),
            "Failed": o.get("failed_posts", 0),
            "Reach (24h)": f"{report.impressions_24h:,}",
            "Engagement (24h)": f"{report.engagement_24h:,}",
            "Connected accounts": o.get("connected_accounts", 0),
        }.items()
    )

    top = ""
    if report.top_posts:
        items = "".join(
            f"<li>eng <b>{p.get('engagement', 0)}</b> · "
            f"imp <b>{p.get('impressions', 0)}</b> — "
            f"{_html_escape(str(p.get('snippet') or p.get('platform_post_id') or ''))}</li>"
            for p in report.top_posts[:5]
        )
        top = f"<h3>Top posts</h3><ol>{items}</ol>"

    growth_html = ""
    g = report.growth
    if g:
        items = "".join(
            f"<li>{_html_escape(str(f['platform']))}"
            + (f" @{_html_escape(str(f['account']))}" if f.get("account") else "")
            + f": <b>{f['end']}</b> followers · <b>{f['delta']:+d}</b>"
            + (f" ({f['rate']:+.1f}%)" if f.get("rate") is not None else "")
            + (f" (prev {f['prev_delta']:+d})" if f.get("prev_delta") is not None else "")
            + (f" · next ~<b>{f['forecast']}</b>" if f.get("forecast") else "")
            + "</li>"
            for f in g.get("followers", [])
        )
        if g.get("non_follower_reach_pct") is not None:
            items += f"<li>IG non-follower reach: <b>{g['non_follower_reach_pct']:.0f}%</b> this month</li>"
        fa = g.get("follower_adds")
        if fa:
            items += f"<li>New followers: <b>{fa['organic']}</b> organic · <b>{fa['paid']}</b> paid</li>"
        if g.get("peak_hours"):
            items += f"<li>Best posting window (UTC): <b>{_html_escape(', '.join(str(h) for h in g['peak_hours']))}</b></li>"
        for p in g.get("funnel", []):
            er = f" · ER <b>{p['er_pct']}%</b>" if p.get("er_pct") is not None else ""
            items += (
                f"<li>{_html_escape(str(p['platform']))}: <b>{p['impressions']}</b> imp → <b>{p['engagement']}</b> eng → <b>{p['clicks']}</b> clicks{er}</li>"
            )
        if items:
            growth_html = f"<h3>Growth (last {report.days}d)</h3><ul>{items}</ul>"

    issue_html = "<p>✅ Nothing needs your attention today.</p>"
    if errors or warnings:
        parts: list[str] = []
        if errors:
            parts.append("<h3 style='color:#b91c1c'>Needs fixing</h3><ul>")
            for i in errors:
                parts.append(f"<li><b>{_html_escape(i.title)}</b>{(' — ' + _html_escape(i.detail)) if i.detail else ''}</li>")
            parts.append("</ul>")
        if warnings:
            parts.append("<h3 style='color:#a16207'>Worth a look</h3><ul>")
            for i in warnings:
                parts.append(f"<li><b>{_html_escape(i.title)}</b>{(' — ' + _html_escape(i.detail)) if i.detail else ''}</li>")
            parts.append("</ul>")
        issue_html = "".join(parts)

    return f"""<!DOCTYPE html>
<html><body style="font-family:system-ui,sans-serif;line-height:1.45;color:#111">
  <h2>Good morning — here's your SocialAuto daily</h2>
  <p style="font-size:16px">{_html_escape(_summary_line(report))}</p>
  <p style="color:#666;font-size:13px">{_html_escape(report.team_name)} · {report.generated_at.strftime("%A %d %B")} · last {report.days} day(s)</p>
  <h3>How yesterday went</h3>
  <table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">
    {rows}
  </table>
  {top}
  {growth_html}
  {issue_html}
  <p style="color:#666;font-size:12px">Also posted to Slack #socialauto · cloudless.gr Social Automation</p>
</body></html>
"""


def _recipients(settings) -> list[str]:
    return [a.strip() for a in (settings.DIGEST_EMAIL_TO or "").split(",") if a.strip()]


def _resolve_from_addr(settings, from_addr: str | None) -> str:
    """Effective From address — SMTP_FROM by default.

    A per-message override is allowed only inside the SMTP_FROM domain so a
    campaign can send as the owner mailbox (e.g. tbaltzakis@cloudless.gr)
    without opening the relay to arbitrary sender domains.
    """
    default = (settings.SMTP_FROM or "noreply@cloudless.gr").strip()
    override = (from_addr or "").strip()
    if not override:
        return default
    default_domain = default.rsplit("@", 1)[-1].strip().lower() if "@" in default else ""
    override_domain = override.rsplit("@", 1)[-1].strip().lower()
    if default_domain and override_domain != default_domain:
        raise ValueError(f"from_addr domain must match SMTP_FROM domain ({default_domain})")
    return override


def _filter_suppressed(addrs: list[str], settings) -> list[str]:
    """Drop recipients matching EMAIL_SUPPRESS_ADDR_PATTERNS (fnmatch, case-insensitive)."""
    raw = getattr(settings, "EMAIL_SUPPRESS_ADDR_PATTERNS", "") or ""
    patterns = [p.strip().lower() for p in raw.split(",") if p.strip()]
    if not patterns:
        return addrs
    keep = [a for a in addrs if not any(fnmatch.fnmatch(a.lower(), p) for p in patterns)]
    dropped = [a for a in addrs if a not in keep]
    if dropped:
        safe_list = [sanitize_log_text(a, max_len=200) for a in dropped]
        logger.info(
            "suppressing email recipients per EMAIL_SUPPRESS_ADDR_PATTERNS: %s",
            safe_list,
        )
    return keep


def _attach_files(msg: EmailMessage, attachments: list[dict]) -> None:
    """Attach files to a message; items with a ``cid`` are inline images."""
    for att in attachments:
        data = att["data"] if isinstance(att["data"], bytes) else Path(att["data"]).read_bytes()
        maintype, _, subtype = (att.get("mime") or "image/png").partition("/")
        cid = att.get("cid")
        msg.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype,
            filename=att["name"],
            cid=f"<{cid}>" if cid else None,
            disposition="inline" if cid else "attachment",
        )


def send_email_smtp(
    *,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    to_addrs: list[str] | None = None,
    attachments: list[dict] | None = None,
    extra_headers: dict[str, str] | None = None,
    reply_to: str | None = None,
    from_name: str | None = None,
    from_addr: str | None = None,
) -> None:
    """Send via local/host SMTP (free Postfix on :25)."""
    settings = get_settings()
    host = (settings.SMTP_HOST or "").strip()
    port = int(settings.SMTP_PORT or 25)
    user = (settings.SMTP_USER or "").strip()
    password = (settings.SMTP_PASSWORD or "").strip()
    from_addr = _resolve_from_addr(settings, from_addr)
    recipients = to_addrs or _recipients(settings)

    if not host or not from_addr or not recipients:
        raise RuntimeError("SMTP not configured. Set SMTP_HOST, SMTP_FROM, DIGEST_EMAIL_TO (local Postfix: SMTP_HOST=host.docker.internal SMTP_PORT=25)")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name or 'SocialAuto'} <{from_addr}>"
    msg["To"] = ", ".join(recipients)
    if reply_to:
        msg["Reply-To"] = reply_to
    for hk, hv in (extra_headers or {}).items():
        msg[hk] = hv
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if attachments:
        _attach_files(msg, attachments)

    # Security: SMTP_SSL_VERIFY defaults to True and should remain True in production.
    # Setting it to False disables certificate validation and exposes MITM risk.
    # Only set SMTP_SSL_VERIFY=False in controlled test environments.
    if not getattr(settings, "SMTP_SSL_VERIFY", True) and getattr(settings, "APP_ENV", "development") == "production":
        logger.warning("SMTP_SSL_VERIFY is False in production — certificate validation disabled (MITM risk)")
    context = ssl.create_default_context()
    if not getattr(settings, "SMTP_SSL_VERIFY", True):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=45, context=context) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=45) as smtp:
            smtp.ehlo()
            # Local Postfix :25 typically has no STARTTLS; optional for 587
            if settings.SMTP_USE_TLS and smtp.has_extn("starttls"):
                smtp.starttls(context=context)
                smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)


def send_email_cloudflare_smtp(
    *,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    to_addrs: list[str] | None = None,
    attachments: list[dict] | None = None,
    extra_headers: dict[str, str] | None = None,
    reply_to: str | None = None,
    from_name: str | None = None,
    from_addr: str | None = None,
) -> None:
    """CF Email Sending over authenticated SMTP (smtp.mx.cloudflare.net:465)."""
    settings = get_settings()
    token = _email_api_token(settings)
    from_addr = _resolve_from_addr(settings, from_addr)
    recipients = to_addrs or _recipients(settings)
    if not token or not from_addr or not recipients:
        raise RuntimeError("Cloudflare SMTP needs CLOUDFLARE_EMAIL_API_TOKEN (Email Sending Edit), SMTP_FROM, and DIGEST_EMAIL_TO")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name or 'SocialAuto'} <{from_addr}>"
    msg["To"] = ", ".join(recipients)
    if reply_to:
        msg["Reply-To"] = reply_to
    for hk, hv in (extra_headers or {}).items():
        msg[hk] = hv
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if attachments:
        _attach_files(msg, attachments)

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(CF_SMTP_HOST, CF_SMTP_PORT, timeout=45, context=context) as smtp:
        smtp.login("api_token", token)
        smtp.send_message(msg)


async def send_email_cloudflare_verified(
    *,
    subject: str,
    text_body: str,
    html_body: str,
    to_addrs: list[str] | None = None,
    attachments: list[dict] | None = None,
    extra_headers: dict[str, str] | None = None,
    reply_to: str | None = None,
    from_name: str | None = None,
    from_addr: str | None = None,
) -> None:
    """Free Cloudflare Email Sending to verified Email Routing destinations only."""
    settings = get_settings()
    account_id = (getattr(settings, "CLOUDFLARE_ACCOUNT_ID", "") or "").strip()
    token = _email_api_token(settings)
    from_addr = _resolve_from_addr(settings, from_addr)
    recipients = to_addrs or _recipients(settings)
    if not account_id or not token or not recipients:
        raise RuntimeError("Cloudflare send needs CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_EMAIL_API_TOKEN (Email Sending Edit), and DIGEST_EMAIL_TO")

    url = CF_EMAIL_SEND_URL.format(account_id=account_id)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    rest_error: str | None = None
    async with httpx.AsyncClient(timeout=60.0) as client:
        for to in recipients:
            resp = await client.post(
                url,
                headers=headers,
                json={
                    "to": to,
                    "from": f"{from_name or 'SocialAuto'} <{from_addr}>",
                    "subject": subject,
                    "html": html_body,
                    "text": text_body,
                    # CF Email Sending carries no arbitrary headers — Reply-To /
                    # List-Unsubscribe ride the SMTP paths (local Postfix and the
                    # CF SMTP-submit fallback below).
                    **({"reply_to": reply_to} if reply_to else {}),
                },
            )
            data = resp.json() if resp.content else {}
            if resp.status_code < 300 and data.get("success"):
                continue
            err = (data.get("errors") or [{}])[0].get("message") or resp.text[:200]
            rest_error = f"Cloudflare Email HTTP {resp.status_code}: {err}"
            logger.warning("CF Email REST failed (%s); trying SMTP submit", rest_error)
            break
        else:
            return

    # SMTP submit is reachable from this WSL host even when REST token scopes differ
    try:
        await asyncio.to_thread(
            send_email_cloudflare_smtp,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            to_addrs=to_addrs,
            attachments=attachments,
            extra_headers=extra_headers,
            reply_to=reply_to,
            from_name=from_name,
        )
    except Exception as smtp_exc:  # noqa: BLE001
        raise RuntimeError(
            f"{rest_error}; SMTP fallback also failed: {smtp_exc}. "
            "Create a Cloudflare API token with Account → Email Sending → Edit, "
            "set CLOUDFLARE_EMAIL_API_TOKEN, EMAIL_PROVIDER=cloudflare, then recreate "
            "social-api/social-worker. DIGEST_EMAIL_TO must be a verified Email Routing "
            "destination (free) or an onboarded sending-domain recipient."
        ) from smtp_exc


async def send_email_mail_outbound(
    *,
    subject: str,
    text_body: str,
    html_body: str,
    to_addrs: list[str],
    category: str,
    reply_to: str | None = None,
    from_name: str | None = None,
    from_addr: str | None = None,
) -> None:
    """POST to the mail-outbound CF worker (send_email binding).

    One call per recipient — the worker accepts a single `to`. Raises on any
    transport/HTTP/validation failure; the caller falls back to the normal
    provider so this lane is strictly additive.
    """
    settings = get_settings()
    url = (getattr(settings, "MAIL_OUTBOUND_URL", "") or "").strip()
    token = (getattr(settings, "MAIL_OUTBOUND_TOKEN", "") or "").strip()
    from_addr = _resolve_from_addr(settings, from_addr)
    if not url or not token:
        raise RuntimeError("mail-outbound needs MAIL_OUTBOUND_URL + MAIL_OUTBOUND_TOKEN")

    sender = f"{from_name or 'SocialAuto'} <{from_addr}>"
    async with httpx.AsyncClient(timeout=30.0) as client:
        for to in to_addrs:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "to": to,
                    "subject": subject,
                    "text": text_body,
                    "html": html_body,
                    "from": sender,
                    "category": category,
                    **({"replyTo": reply_to} if reply_to else {}),
                },
            )
            if resp.status_code >= 300:
                raise RuntimeError(f"mail-outbound HTTP {resp.status_code}: {resp.text[:200]}")


SENT_ARCHIVE_HEADER = "X-Cloudless-Sent-Archive"


def _addr_domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower() if "@" in addr else ""


async def _archive_sent_copy(
    *,
    settings,
    subject: str,
    text_body: str,
    html_body: str,
    to_addrs: list[str],
    reply_to: str | None,
    from_name: str | None,
    from_addr: str | None,
) -> None:
    """Best-effort Sent-folder copy of every outbound customer email.

    Sends a second message to the SMTP_USER Maildir (omv-ha dovecot)
    carrying SENT_ARCHIVE_HEADER; the mailbox Sieve rule files it into
    "Sent". Transport-agnostic — covers the mail-outbound worker, CF
    SMTP and plain SMTP lanes alike. Internal @<own-domain> mail is
    skipped: it already lands in the same inbox via inbound routing.
    Never raises — archiving must not break a real send.
    """
    try:
        own_domain = _addr_domain(settings.SMTP_FROM or "")
        external = [a for a in to_addrs if own_domain and _addr_domain(a) != own_domain]
        archive_addr = (settings.SMTP_USER or "").strip()
        if not external or not archive_addr:
            return
        original_to = ", ".join(to_addrs).replace("\r", " ").replace("\n", " ")[:500]
        await asyncio.to_thread(
            send_email_smtp,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            to_addrs=[archive_addr],
            extra_headers={
                SENT_ARCHIVE_HEADER: "1",
                "X-Cloudless-Original-To": original_to,
            },
            reply_to=reply_to,
            from_name=from_name,
            from_addr=_resolve_from_addr(settings, from_addr),
        )
    except Exception as exc:  # noqa: BLE001 — archive is advisory
        logger.warning("sent-archive copy failed (send unaffected): %s", exc)


async def _dispatch_send_email(
    *,
    settings,
    provider: str,
    subject: str,
    text_body: str,
    html: str,
    to_addrs: list[str] | None,
    attachments: list[dict] | None,
    extra_headers: dict[str, str] | None,
    reply_to: str | None,
    from_name: str | None,
    from_addr: str | None,
    category: str,
) -> None:
    # mail-outbound worker lane: preferred-but-optional. Attachments AND
    # extra_headers force the classic path — the worker's /send contract
    # carries neither (campaign List-Unsubscribe / mailto headers ride SMTP).
    if getattr(settings, "CF_EMAIL_ENABLED", False) and not attachments and not extra_headers:
        try:
            await send_email_mail_outbound(
                subject=subject,
                text_body=text_body,
                html_body=html,
                to_addrs=to_addrs or _recipients(settings),
                category=category,
                reply_to=reply_to,
                from_name=from_name,
                from_addr=from_addr,
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("mail-outbound lane failed (%s) — falling back to %s", exc, provider)

    if provider in {"cloudflare", "cf"}:
        # The REST API carries no attachments — SMTP submit (its built-in
        # fallback) does. Skip REST entirely when attachments are present.
        if attachments:
            await asyncio.to_thread(
                send_email_cloudflare_smtp,
                subject=subject,
                text_body=text_body,
                html_body=html,
                to_addrs=to_addrs,
                attachments=attachments,
                extra_headers=extra_headers,
                reply_to=reply_to,
                from_name=from_name,
                from_addr=from_addr,
            )
            return
        await send_email_cloudflare_verified(
            subject=subject,
            text_body=text_body,
            html_body=html,
            to_addrs=to_addrs,
            extra_headers=extra_headers,
            reply_to=reply_to,
            from_name=from_name,
            from_addr=from_addr,
        )
        return

    await asyncio.to_thread(
        send_email_smtp,
        subject=subject,
        text_body=text_body,
        html_body=html,
        to_addrs=to_addrs,
        attachments=attachments,
        extra_headers=extra_headers,
        reply_to=reply_to,
        from_name=from_name,
        from_addr=from_addr,
    )


async def send_email(
    *,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    to_addrs: list[str] | None = None,
    attachments: list[dict] | None = None,
    extra_headers: dict[str, str] | None = None,
    reply_to: str | None = None,
    from_name: str | None = None,
    from_addr: str | None = None,
    category: str = "ops-alert",
) -> None:
    settings = get_settings()
    html = html_body or f"<pre>{_html_escape(text_body)}</pre>"
    provider = (settings.EMAIL_PROVIDER or "local").strip().lower()

    # CI/e2e registrations point at non-existent mailboxes — suppress before any
    # provider is invoked so Postfix doesn't bounce them to the admin inbox.
    if to_addrs is not None:
        to_addrs = _filter_suppressed(to_addrs, settings)
        if not to_addrs:
            logger.info("send_email suppressed — all recipients match EMAIL_SUPPRESS_ADDR_PATTERNS")
            return

    await _dispatch_send_email(
        settings=settings,
        provider=provider,
        subject=subject,
        text_body=text_body,
        html=html,
        to_addrs=to_addrs,
        attachments=attachments,
        extra_headers=extra_headers,
        reply_to=reply_to,
        from_name=from_name,
        from_addr=from_addr,
        category=category,
    )
    await _archive_sent_copy(
        settings=settings,
        subject=subject,
        text_body=text_body,
        html_body=html,
        to_addrs=to_addrs if to_addrs is not None else _recipients(settings),
        reply_to=reply_to,
        from_name=from_name,
        from_addr=from_addr,
    )


async def email_digest(report: DigestReport) -> DigestReport:
    settings = get_settings()
    if not (settings.DIGEST_EMAIL_TO or "").strip():
        report.email_error = "DIGEST_EMAIL_TO not set"
        return report

    if settings.DIGEST_EMAIL_ISSUES_ONLY and not report.issues:
        report.email_error = "skipped (no issues; DIGEST_EMAIL_ISSUES_ONLY=true)"
        return report

    provider = (settings.EMAIL_PROVIDER or "local").strip().lower()
    if provider == "local" and not (settings.SMTP_HOST or "").strip():
        report.email_error = "SMTP_HOST not set for free local Postfix"
        return report

    try:
        await send_email(
            subject=digest_email_subject(report),
            text_body=digest_to_plaintext(report),
            html_body=digest_to_html(report),
        )
        report.emailed = True
    except Exception as exc:  # noqa: BLE001
        report.email_error = str(exc) or repr(exc)
        logger.exception("Failed to email digest")
    return report
