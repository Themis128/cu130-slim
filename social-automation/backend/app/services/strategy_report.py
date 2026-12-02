"""Daily social-media strategy report → email.

End-of-day companion to the Slack ops digest: instead of "what broke",
answers "what should I do tomorrow". Built from the insights engine
(30-day window: momentum, best posting windows, benchmarks, format and
channel recommendations) plus the last-24h digest numbers.

The narrative action list is written by the text inference chain
(DMR → Cloudflare Workers AI); when inference is unavailable the report
falls back to the insights engine's rule-based recommendations, so the
email always goes out.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.content import MediaAsset, Post, PostStatus, PostTarget
from app.models.user import Team
from app.services.email_digest import _html_escape, send_email
from app.services.insights_engine import build_team_insights
from app.services.publishing import _media_public_url
from app.services.slack_digest import DigestReport, build_daily_digest
from app.services.tiktok_api import is_tiktok_publish_id

logger = logging.getLogger(__name__)

_MAX_ACTIONS = 6
_MAX_POSTS_PER_PLATFORM = 4
_CONTENT_PREVIEW_CHARS = 90
_RECENT_POSTS_DAYS = 7

# Follower thresholds where each platform's monetization unlocks — the
# "money gates" the growth strategy optimizes toward. Ordered ascending.
# LinkedIn is absent on purpose: its realistic monetization at our scale is
# selling services to the existing audience (BrandLink is invite-only and
# video-gated), so it gets a KPI note rather than a follower gate.
_MONETIZATION_GATES: dict[str, list[tuple[int, str]]] = {
    "instagram": [
        (50, "benchmark tracking"),
        (10_000, "Subscriptions · Live Badges · Gifts"),
    ],
    "facebook": [
        (500, "Stars (held 30 consecutive days)"),
        (10_000, "in-stream ads · content monetization"),
    ],
    "tiktok": [
        (10_000, "Creator Rewards (+ 100K views/30d, personal acct)"),
    ],
    "youtube": [
        (1_000, "Partner Program (+ 4K watch hrs)"),
    ],
}
_KPI_PLATFORM = "instagram"  # growth bet — the single KPI that unlocks the rest


# Canonical display casing for platform names — naive .capitalize()/.title()
# produces "Linkedin"/"Tiktok" which reads as typos in generated media/briefs.
PLATFORM_DISPLAY: dict[str, str] = {
    "linkedin": "LinkedIn",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "threads": "Threads",
    "twitter": "X (Twitter)",
    "x": "X (Twitter)",
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "viber": "Viber",
    "bluesky": "Bluesky",
    "youtube": "YouTube",
}


def platform_display(name: str | None) -> str:
    """Canonical casing for a platform slug; falls back to capitalize()."""
    if not name:
        return "—"
    return PLATFORM_DISPLAY.get(name.lower(), name.capitalize())


@dataclass
class BriefMedia:
    """One media asset attached to a recent published post."""

    filename: str | None = None
    mime_type: str | None = None
    url: str | None = None
    is_image: bool = False


# Platforms that cannot publish media-less posts — a published target with
# zero assets here means media was genuinely lost, not a text post.
_MEDIA_REQUIRED_PLATFORMS = {"instagram", "tiktok", "pinterest", "youtube", "snapchat"}


@dataclass
class BriefPost:
    """A published post summary for the strategy brief media section."""

    post_id: str
    content_preview: str = ""
    published_at: datetime | None = None
    platform_url: str | None = None
    media: list[BriefMedia] = field(default_factory=list)
    missing_media: bool = False
    pending_inbox: bool = False  # TikTok MEDIA_UPLOAD draft awaiting app publish

    @property
    def id_prefix(self) -> str:
        return (self.post_id or "")[:8]


@dataclass
class PlaybookItem:
    """One scheduled action for tomorrow — parsed from the action text so it
    can be rendered both as friendly prose and as a machine-readable
    deployment block for an automation agent."""

    instruction: str
    platform: str = ""
    time_athens: str = ""  # "HH:MM" Athens local
    format: str = ""  # text | image | carousel | video
    media_required: bool = False
    rescheduled_from: str = ""  # original time when auto-shifted for a slot conflict


_KNOWN_PLATFORMS = (
    "linkedin",
    "instagram",
    "facebook",
    "threads",
    "twitter",
    "x",
    "tiktok",
    "telegram",
    "whatsapp",
    "youtube",
)
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def _parse_playbook_item(action: str) -> PlaybookItem:
    """Extract platform / Athens time / format hints from an action line.

    Anything not recognised is left blank — the full instruction text is
    always carried through, so no detail is lost for the agent.
    """
    low = action.lower()
    # A leading "Platform [-,] HH:MM [-,] format" prefix names the TARGET —
    # later platform/format mentions are usually the repurpose source
    # ("TikTok - 12:00 - Video - Repurpose the Instagram carousel ...").
    lead = re.match(
        r"^\s*(?:\d+[.)]\s*)?(" + "|".join(_KNOWN_PLATFORMS) + r")\b\s*[-–—,:]",
        low,
    )
    if lead:
        platform = lead.group(1)
    else:
        # The destination platform usually follows a preposition ("post on
        # Threads", "share to LinkedIn"); a platform mentioned earlier may be
        # the source ("repurpose a top LinkedIn post …"). Prefer
        # preposition-led mentions, else the last mention.
        prep_hits = [
            m.group(1)
            for m in re.finditer(
                r"\b(?:on|to|for|via|over)\s+(?:the\s+)?(" + "|".join(_KNOWN_PLATFORMS) + r")\b",
                low,
            )
        ]
        if prep_hits:
            platform = prep_hits[0]
        else:
            mentions = [m.group(0) for m in re.finditer(r"\b(" + "|".join(_KNOWN_PLATFORMS) + r")\b", low)]
            platform = mentions[-1] if mentions else ""
    if platform == "x":
        platform = "twitter"
    m = _TIME_RE.search(action)
    time_athens = f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""
    fmt = ""
    if lead:
        # "platform - hh:mm - format - body": the format token sits in one
        # of the first dash/comma-separated segments after the platform.
        for seg in re.split(r"[-–—,]", low)[1:3]:
            tok = seg.strip().split(" ")[0]
            if tok in {"carousel", "video", "reel", "image", "photo", "text", "story"}:
                fmt = {"reel": "video", "photo": "image"}.get(tok, tok)
                break
    if not fmt and "carousel" in low:
        fmt = "carousel"
    elif "video" in low or "reel" in low:
        fmt = "video"
    elif re.search(r"\b(image|photo|media-rich|media)\b", low):
        fmt = "image"
    elif re.search(r"\btext\b", low):
        fmt = "text"
    return PlaybookItem(
        instruction=action,
        platform=platform,
        time_athens=time_athens,
        format=fmt,
        media_required=fmt in {"image", "carousel", "video", "story"},
    )


_ACTION_ENVELOPE_RE = re.compile(
    r"^\s*(?:\d+[.)]\s*)?(?:" + "|".join(_KNOWN_PLATFORMS) + r")\b\s*[-–—,:]\s*"
    r"\d{1,2}:\d{2}\s*[-–—,]\s*[^-–—]{1,30}?\s*[-–—,]\s*",
    re.IGNORECASE,
)


def _action_topic(instruction: str) -> str:
    """Playbook line minus its ``platform - HH:MM - format -`` envelope.

    The envelope is scheduling metadata, not subject matter — feeding it to
    copy/media prompts produced off-topic output (the 2026-11-06 LinkedIn
    post got a generic "LinkedIn marketing" image because the image prompt
    was built from the raw instruction)."""
    return _ACTION_ENVELOPE_RE.sub("", instruction or "", count=1).strip()


def _agent_playbook_block(items: list[PlaybookItem], tz_name: str) -> str:
    """Machine-readable playbook for a Devin/automation agent — JSON fenced
    block that can be pasted verbatim. Times are Athens local; the agent is
    expected to convert to UTC when scheduling via the SocialAuto API."""
    payload = {
        "timezone": tz_name,
        "source": "socialauto-daily-strategy-brief",
        "actions": [
            {
                "platform": it.platform or None,
                "time_local": it.time_athens or None,
                "format": it.format or None,
                "media_required": it.media_required,
                "rescheduled_from": it.rescheduled_from or None,
                "instruction": it.instruction,
            }
            for it in items
        ],
    }
    return "```json\n" + json.dumps(payload, indent=2, ensure_ascii=False) + "\n```"


def _resolve_slot_conflicts(items: list[PlaybookItem]) -> list[PlaybookItem]:
    """Shift duplicate platform+time slots — the LLM is told not to emit them
    but sometimes does. Second and later occurrences move +90 min (capped at
    22:59) and keep ``rescheduled_from`` so the agent block stays honest."""
    seen: set[tuple[str, str]] = set()
    for it in items:
        if not it.platform or not it.time_athens:
            continue
        while (it.platform, it.time_athens) in seen:
            hh, mm = int(it.time_athens[:2]), int(it.time_athens[3:])
            mm += 90
            hh += mm // 60
            mm %= 60
            if not it.rescheduled_from:
                it.rescheduled_from = it.time_athens
            if hh > 22:
                it.time_athens = "22:59"
                break  # end of day — accept the slot rather than loop forever
            it.time_athens = f"{hh:02d}:{mm:02d}"
        seen.add((it.platform, it.time_athens))
    return items


# n8n workflow webhooks that can execute a playbook action, keyed by
# (platform, format). Instagram/TikTok have no text-only pipeline —
# their platform defaults map to the media workflow instead.
_AUTOMATION_WEBHOOKS: dict[tuple[str, str], str] = {
    ("linkedin", "text"): "linkedin-text-post",
    ("linkedin", "image"): "linkedin-image-post",
    ("linkedin", "carousel"): "cloudless-carousel",
    ("instagram", "text"): "instagram-text-post",
    ("instagram", "image"): "instagram-image-post",
    ("instagram", "carousel"): "instagram-carousel-post",
    ("facebook", "text"): "facebook-text-post",
    ("facebook", "image"): "facebook-image-post",
    ("threads", "text"): "threads-text-post",
    ("twitter", "text"): "twitter-text-post",
    ("twitter", "image"): "twitter-image-post",
    ("tiktok", "text"): "tiktok-text-post",
    ("tiktok", "video"): "tiktok-video-post",
}
_AUTOMATION_DEFAULT_FORMAT = {"instagram": "image", "tiktok": "video"}


def automation_plan(report: StrategyReport, *, target_date: date | None = None) -> dict[str, Any]:
    """The brief's playbook as a machine-readable plan for automation.

    Same parsed/slot-resolved items the email's agent block renders, plus a
    resolved UTC ``schedule_at`` (target_date at the Athens time — default
    tomorrow) and the n8n ``webhook`` that can execute each action, so
    workflows can create scheduled posts at the measured best windows
    instead of firing on fixed crons.
    """
    tz = ZoneInfo(report.timezone)
    day = target_date or (report.generated_at.astimezone(tz) + timedelta(days=1)).date()
    items = sorted(
        _resolve_slot_conflicts([_parse_playbook_item(a) for a in report.actions]),
        key=lambda it: it.time_athens or "99:99",
    )
    actions: list[dict[str, Any]] = []
    for it in items:
        fmt = it.format or _AUTOMATION_DEFAULT_FORMAT.get(it.platform, "")
        schedule_at = None
        if it.time_athens:
            hh, mm = int(it.time_athens[:2]), int(it.time_athens[3:])
            local = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            schedule_at = local.astimezone(UTC).isoformat()
        actions.append(
            {
                "platform": it.platform or None,
                "format": fmt or None,
                "time_local": it.time_athens or None,
                "schedule_at": schedule_at,
                "media_required": it.media_required or fmt in {"image", "carousel", "video"},
                "webhook": _AUTOMATION_WEBHOOKS.get((it.platform, fmt or it.format or "")),
                "rescheduled_from": it.rescheduled_from or None,
                "instruction": it.instruction,
                "topic": _action_topic(it.instruction) or it.instruction,
            }
        )
    return {
        "generated_at": report.generated_at.isoformat(),
        "timezone": report.timezone,
        "target_date": day.isoformat(),
        "team_name": report.team_name,
        "llm_used": report.llm_used,
        "actions": actions,
    }


async def execute_report_actions(
    db: AsyncSession,
    team: Team,
    report: StrategyReport,
    *,
    target_date: date | None = None,
) -> list[dict[str, Any]]:
    """Schedule the brief's playbook as real posts through the same
    executor chain the monetization report uses (copy → quality pipeline →
    media → brand compliance → schedule), targeting *tomorrow* — the
    playbook's stated horizon.

    Playbook items are prose-parsed, so anything the parser couldn't resolve
    to a platform is skipped rather than guessed. Idempotent per
    ``strategy_action`` hash — a rerun of the same brief never re-schedules.
    """
    from app.services.monetization_executor import schedule_report_actions
    from app.services.monetization_report import MonetizationAction

    if not report.actions:
        return []
    tz = ZoneInfo(report.timezone)
    day = target_date or (report.generated_at.astimezone(tz) + timedelta(days=1)).date()
    items = _resolve_slot_conflicts([_parse_playbook_item(a) for a in report.actions])
    actions = [
        MonetizationAction(
            platform=it.platform,
            instruction=it.instruction,
            time_athens=it.time_athens,
            format=it.format or _AUTOMATION_DEFAULT_FORMAT.get(it.platform, ""),
        )
        for it in items
        if it.platform
    ]
    if not actions:
        return []
    learned_hours = {name: p["best_hour_athens"][0] for name, p in (report.insights.get("platforms") or {}).items() if p.get("best_hour_athens")}
    report.scheduled = await schedule_report_actions(
        db,
        team,
        actions,
        report_date=report.generated_at.astimezone(tz).date().isoformat(),
        learned_hours=learned_hours,
        source="strategy-brief",
        dedup_field="strategy_action",
        max_actions=_MAX_ACTIONS,
        target_date=day,
    )
    return report.scheduled


@dataclass
class StrategyReport:
    generated_at: datetime
    timezone: str
    team_name: str
    insights: dict[str, Any] = field(default_factory=dict)
    digest: DigestReport | None = None
    actions: list[str] = field(default_factory=list)
    llm_used: bool = False
    emailed: bool = False
    email_error: str | None = None
    recent_posts_by_platform: dict[str, list[BriefPost]] = field(default_factory=dict)
    initiatives: list[dict[str, Any]] = field(default_factory=list)
    # 3P pillar coverage — {name, posts} per pillar over the insight window
    pillar_coverage: list[dict[str, Any]] = field(default_factory=list)
    # Connected messaging-only channels (whatsapp/telegram) — they publish
    # nothing, so they get an explicit note instead of a silent absence.
    messaging_channels: list[str] = field(default_factory=list)
    # Per-action executor outcomes when the playbook is materialised
    # (execute_report_actions) — {platform, instruction, status, …}.
    scheduled: list[dict[str, Any]] = field(default_factory=list)

    def subject(self) -> str:
        day = self.generated_at.astimezone(ZoneInfo(self.timezone)).strftime("%Y-%m-%d")
        errors = sum(1 for i in (self.digest.issues if self.digest else []) if i.severity == "error")
        if errors:
            return f"[SocialAuto] Strategy brief {day} — {errors} issue(s) need attention"
        return f"[SocialAuto] Strategy brief {day} — tomorrow's playbook"

    # ── Rendering ────────────────────────────────────────────────────────

    def to_text(self) -> str:
        tz = ZoneInfo(self.timezone)
        when = self.generated_at.astimezone(tz).strftime("%a %d %b %Y %H:%M %Z")
        lines = [
            "SocialAuto daily strategy brief",
            f"{self.team_name} · {when}",
            "",
        ]
        if self.digest:
            d = self.digest
            lines += [
                "LAST 24H",
                f"  Impressions {d.impressions_24h} · engagement {d.engagement_24h} · {d.overview.get('connected_accounts', 0)} accounts connected",
                "",
            ]
        lines.append("PLATFORM PULSE (30d)")
        for name, p in self._platform_rows():
            mom_s = self._mom_str(p)
            verdict = self._bench_cell(p)
            window = self._best_window(p)
            er_s = self._er_str(p)
            imp = p.get("impressions")
            imp_s = str(imp) if isinstance(imp, int | float) else "n/a"
            flag = " [sync⚠]" if p.get("data_warnings") else ""
            lines.append(
                f"  {name}{flag}: {p.get('posts', 0)} posts · {imp_s} impressions · "
                f"eng {p.get('engagement', 0)} · avg ER {er_s} · "
                f"7d momentum {mom_s} · {verdict} · best {window} · "
                f"confidence {p.get('confidence', 'low')}"
            )
        warned = [f"{n}: {p['data_warnings'][0]}" for n, p in self._platform_rows() if p.get("data_warnings")]
        for w in warned:
            lines.append(f"  ⚠ {w}")
        limited = [
            f"{n}: {p['platform_limits'][0]}" + (f" (+{len(p['platform_limits']) - 1} more)" if len(p["platform_limits"]) > 1 else "")
            for n, p in self._platform_rows()
            if p.get("platform_limits")
        ]
        if limited:
            lines.append(f"  ℹ platform limits (external): {'; '.join(limited)}")
        if self.messaging_channels:
            lines.append(f"  ℹ messaging (connected, no post metrics): {', '.join(self.messaging_channels)}")
        takeaway = self._pulse_takeaway()
        if takeaway:
            lines.append(f"  → {takeaway}")
        lines.append("")
        if self.pillar_coverage:
            lines.append("CONTENT PILLARS (30d)")
            for c in self.pillar_coverage:
                tag = "  ⚠ starved" if c["posts"] == 0 else ""
                lines.append(f"  {c['name']}: {c['posts']} posts{tag}")
            starved = [c["name"] for c in self.pillar_coverage if c["posts"] == 0]
            if starved:
                lines.append(f"  → post from {starved[0]} next — it's had zero coverage")
            lines.append("")
        milestones = self._milestone_rows()
        if milestones:
            lines.append("MONETIZATION MILESTONES")
            for name, cur, progress, _to_go in milestones:
                lines.append(f"  {name}: {cur:,} followers · next: {progress}")
            kpi = [r for r in milestones if r[0] == _KPI_PLATFORM]
            if kpi and kpi[0][3] is not None:
                lines.append(f"  → KPI: {_KPI_PLATFORM} followers — {kpi[0][3]:,} to the next gate")
            lines.append("")
        lines.extend(self._recent_posts_text(tz))
        lines.append("TOMORROW'S PLAYBOOK")
        if self.actions:
            for i, a in enumerate(self.actions, 1):
                lines.append(f"  {i}. {a}")
            items = sorted(
                _resolve_slot_conflicts([_parse_playbook_item(a) for a in self.actions]),
                key=lambda it: it.time_athens or "99:99",
            )
            for it in items:
                if it.rescheduled_from:
                    lines.append(f"  → {it.platform} moved {it.rescheduled_from} → {it.time_athens} (duplicate slot)")
            lines.append("")
            lines.append("AGENT DEPLOYMENT BLOCK — paste to your Devin agent")
            lines.append(_agent_playbook_block(items, self.timezone))
        if self.scheduled:
            lines.append("")
            lines.append("QUEUED BY THE PLATFORM")
            for r in self.scheduled:
                when = f" @ {r['scheduled_at']}" if r.get("scheduled_at") else ""
                reason = f" — {r['reason']}" if r.get("reason") else ""
                lines.append(f"  [{r.get('status', '?')}] {r.get('platform', '?')}{when}{reason}")
        if not self.actions:
            lines.append("  No actions generated — publish consistently and re-check tomorrow.")
        lines.extend(self._initiatives_text())
        issues = self.digest.issues if self.digest else []
        if issues:
            lines.append("")
            lines.append("DATA GAPS / ISSUES")
            for iss in issues[:6]:
                lines.append(f"  [{iss.severity}] {iss.title}" + (f" — {iss.detail}" if iss.detail else ""))
        lines.append("")
        lines.append("Cloudless · Clear skies. Zero friction.")
        return "\n".join(lines)

    def to_html(self) -> str:
        tz = ZoneInfo(self.timezone)
        when = self.generated_at.astimezone(tz).strftime("%a %d %b %Y %H:%M %Z")
        esc = _html_escape

        digest_block = ""
        if self.digest:
            d = self.digest
            digest_block = f"""
  <h3>Last 24h</h3>
  <table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">
    <tr><td>Impressions</td><td><b>{d.impressions_24h}</b></td>
        <td>Engagement</td><td><b>{d.engagement_24h}</b></td></tr>
    <tr><td>Connected accounts</td><td><b>{d.overview.get("connected_accounts", 0)}</b></td>
        <td>Posts created (24h)</td><td><b>{d.overview.get("total_posts", 0)}</b></td></tr>
  </table>"""

        rows = "".join(
            "<tr>"
            f"<td><b>{esc(name)}</b>" + (" <span title='collection issues'>⚠</span>" if p.get("data_warnings") else "") + "</td>"
            f"<td>{p.get('posts', 0)}</td>"
            f"<td>{p.get('impressions', 'n/a')}</td>"
            f"<td>{p.get('engagement', 0)}</td>"
            f"<td>{esc(self._er_str(p))}</td>"
            f"<td>{esc(self._mom_str(p))}</td>"
            f"<td>{esc(self._bench_cell(p))}</td>"
            f"<td>{esc(self._best_window(p))}</td>"
            f"<td>{esc(p.get('confidence', 'low'))}</td>"
            "</tr>"
            for name, p in self._platform_rows()
        )
        warn_notes = "; ".join(
            f"{name}: {p['data_warnings'][0]}" + (f" (+{len(p['data_warnings']) - 1} more)" if len(p["data_warnings"]) > 1 else "")
            for name, p in self._platform_rows()
            if p.get("data_warnings")
        )
        limit_notes = "; ".join(
            f"{name}: {p['platform_limits'][0]}" + (f" (+{len(p['platform_limits']) - 1} more)" if len(p["platform_limits"]) > 1 else "")
            for name, p in self._platform_rows()
            if p.get("platform_limits")
        )
        takeaway = self._pulse_takeaway()
        platform_block = (
            (
                "<h3>Platform pulse (30 days)</h3>"
                '<table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">'
                "<tr><th align='left'>Platform</th><th>Posts</th><th>Impressions</th>"
                "<th>Engagement</th><th>Avg ER</th><th>7d momentum</th>"
                "<th>vs benchmark</th><th>Best window</th><th>Confidence</th></tr>"
                f"{rows}</table>"
                + (f"<p style='color:#374151;font-size:13px'>→ {esc(takeaway)}</p>" if takeaway else "")
                + (f"<p style='color:#a16207;font-size:12px'>⚠ sync gaps — {esc(warn_notes)}</p>" if warn_notes else "")
                + (f"<p style='color:#6b7280;font-size:12px'>ℹ platform limits (external, no action) — {esc(limit_notes)}</p>" if limit_notes else "")
            )
            if rows
            else "<p><i>No platform data yet — publish a few posts, then re-check.</i></p>"
        ) + (
            f"<p style='color:#6b7280;font-size:12px'>ℹ messaging (connected, no post metrics) — {esc(', '.join(self.messaging_channels))}</p>"
            if self.messaging_channels
            else ""
        )

        recent_block = self._recent_posts_html(tz, esc)

        action_rows = ""
        agent_block_html = ""
        if self.actions:
            items = sorted(
                _resolve_slot_conflicts([_parse_playbook_item(a) for a in self.actions]),
                key=lambda it: it.time_athens or "99:99",
            )
            action_rows = "".join(
                "<tr>"
                f"<td><b>{esc(it.time_athens or '—')}</b>"
                + (f" <span style='color:#a16207;font-size:11px'>(was {esc(it.rescheduled_from)})</span>" if it.rescheduled_from else "")
                + "</td>"
                f"<td>{esc(platform_display(it.platform))}</td>"
                f"<td>{esc(it.format.capitalize() if it.format else '—')}"
                f"{' 📎' if it.media_required else ''}</td>"
                f"<td>{esc(it.instruction)}</td>"
                "</tr>"
                for it in items
            )
            agent_block_html = (
                "<details style='margin-top:14px'><summary style='cursor:pointer;"
                "color:#374151;font-size:13px'>🤖 Agent deployment block — "
                "expand and paste to your Devin agent</summary>"
                f"<pre style='background:#f3f4f6;border:1px solid #e5e7eb;"
                f"border-radius:6px;padding:10px;font-size:12px;overflow-x:auto'>"
                f"{esc(_agent_playbook_block(items, self.timezone))}</pre></details>"
            )
        actions_block = (
            "<h3>Tomorrow's playbook</h3>"
            '<table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">'
            "<tr><th>Time (Athens)</th><th>Platform</th><th>Format</th><th align='left'>What &amp; why</th></tr>"
            f"{action_rows}</table>{agent_block_html}"
            f"<p style='color:#666;font-size:12px'>"
            f"{'AI-written from your metrics' if self.llm_used else 'Rule-based recommendations (AI writer unavailable)'}</p>" + self._scheduled_html(esc)
            if action_rows
            else "<p><i>No actions generated — publish consistently and re-check tomorrow.</i></p>"
        )

        pillar_block = ""
        if self.pillar_coverage:
            p_rows = "".join(
                f"<tr><td><b>{esc(c['name'])}</b></td><td>{c['posts']}</td><td>{'⚠ starved — post from this pillar next' if c['posts'] == 0 else ''}</td></tr>"
                for c in self.pillar_coverage
            )
            pillar_block = (
                "<h3>Content pillars (30d)</h3>"
                '<table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">'
                "<tr><th align='left'>Pillar</th><th>Posts</th><th align='left'>Note</th></tr>"
                f"{p_rows}</table>"
            )

        milestones_block = ""
        milestones = self._milestone_rows()
        if milestones:
            m_rows = "".join(f"<tr><td><b>{esc(name)}</b></td><td>{cur:,}</td><td>{esc(progress)}</td></tr>" for name, cur, progress, _to_go in milestones)
            kpi = [r for r in milestones if r[0] == _KPI_PLATFORM]
            kpi_note = (
                f"<p style='color:#374151;font-size:13px'>→ KPI: {esc(_KPI_PLATFORM)} followers — {kpi[0][3]:,} to the next gate</p>"
                if kpi and kpi[0][3] is not None
                else ""
            )
            milestones_block = (
                "<h3>Monetization milestones</h3>"
                '<table cellpadding="6" cellspacing="0" border="1" style="border-collapse:collapse">'
                "<tr><th align='left'>Platform</th><th>Followers</th>"
                "<th align='left'>Next gate</th></tr>"
                f"{m_rows}</table>{kpi_note}"
            )

        initiatives_block = self._initiatives_html(esc)

        issues = self.digest.issues if self.digest else []
        issues_block = ""
        if issues:
            issue_items = "".join(f"<li><b>{esc(iss.title)}</b>{(' — ' + esc(iss.detail)) if iss.detail else ''}</li>" for iss in issues[:6])
            issues_block = f"<h3 style='color:#a16207'>Data gaps / issues</h3><ul>{issue_items}</ul>"

        return f"""<!DOCTYPE html>
<html><body style="font-family:system-ui,sans-serif;line-height:1.45;color:#111;max-width:720px">
  <h2>SocialAuto daily strategy brief</h2>
  <p>{esc(self.team_name)} · {esc(when)}</p>
  {digest_block}
  {platform_block}
  {pillar_block}
  {milestones_block}
  {recent_block}
  {actions_block}
  {initiatives_block}
  {issues_block}
  <p style="color:#666;font-size:12px">Sources: SocialAuto insights engine · ops digest in Slack #socialauto</p>
</body></html>"""

    # ── Helpers ──────────────────────────────────────────────────────────

    def _platform_rows(self) -> list[tuple[str, dict[str, Any]]]:
        platforms = self.insights.get("platforms") or {}
        # Focus order from the engine's best-practice tiers, then name.
        tier_rank = {"primary": 0, "secondary": 1, "last": 2}
        return sorted(
            platforms.items(),
            key=lambda kv: (tier_rank.get(kv[1].get("focus_tier", "last"), 3), kv[0]),
        )

    def _milestone_rows(self) -> list[tuple[str, int, str, int | None]]:
        """(platform, followers_now, progress_text, followers_to_next_gate).

        One row per platform that has a follower-gated monetization step
        still ahead of it — the brief's "distance to money" table."""
        rows: list[tuple[str, int, str, int | None]] = []
        for name, p in self._platform_rows():
            cur = (p.get("follower_growth") or {}).get("current")
            gates = _MONETIZATION_GATES.get(name)
            if cur is None or not gates:
                continue
            nxt = next(((g, lbl) for g, lbl in gates if cur < g), None)
            if nxt is None:
                g, lbl = gates[-1]
                rows.append((name, cur, f"{lbl} — reached ✓", None))
            else:
                g, lbl = nxt
                rows.append((name, cur, f"{lbl} at {g:,} ({g - cur:,} to go)", g - cur))
        return rows

    def _scheduled_html(self, esc) -> str:
        """QUEUED BY THE PLATFORM block — what the executor actually did
        with the playbook (scheduled / drafted / skipped + reason)."""
        if not self.scheduled:
            return ""
        rows = "".join(
            f"<tr><td>{esc(str(r.get('platform') or '—'))}</td>"
            f"<td>{esc(str(r.get('status') or '—'))}</td>"
            f"<td>{esc(str(r.get('scheduled_at') or '—'))}</td>"
            f"<td>{esc(str(r.get('reason') or ''))}</td></tr>"
            for r in self.scheduled
        )
        return (
            "<h4 style='margin-bottom:4px'>Queued by the platform</h4>"
            '<table cellpadding="6" cellspacing="0" border="1" '
            "style='border-collapse:collapse;font-size:13px'>"
            "<tr><th align='left'>Platform</th><th>Status</th>"
            "<th>Slot (Athens)</th><th align='left'>Note</th></tr>"
            f"{rows}</table>"
        )

    def _initiatives_text(self) -> list[str]:
        """GROWTH INITIATIVES section — sent / accepted / pending / credits."""
        if not self.initiatives:
            return []
        lines = ["", "GROWTH INITIATIVES"]
        for i in self.initiatives:
            label = i.get("initiative") or i["event_type"]
            if i.get("units"):
                sent = f"{i['units']} sent"
                if i.get("units_this_month") is not None and (i["units_this_month"] != i["units"]):
                    sent += f" ({i['units_this_month']} this month)"
            else:
                sent = f"{i['events']} event{'s' if i['events'] != 1 else ''}"
            lines.append(f"  {label} ({i['platform']}): {sent}")
            funnel = []
            if i.get("accepted_est") is not None:
                funnel.append(f"~{i['accepted_est']} accepted (new followers)")
            if i.get("pending_est"):
                funnel.append(f"~{i['pending_est']} still waiting")
            if i.get("declined"):
                funnel.append(f"{i['declined']} declined")
            if i.get("conversion_pct") is not None:
                funnel.append(f"{i['conversion_pct']}% acceptance rate")
            if funnel:
                lines.append(f"    {' · '.join(funnel)}")
            if i.get("followers_start") is not None:
                lines.append(f"    Page followers: {i['followers_start']} → {i['followers_now']} ({i['followers_delta']:+d})")
            if i.get("credits_left") is not None:
                lines.append(
                    f"    Invitation credits: ~{i['credits_left']} of "
                    f"{i['monthly_cap']} left this month — every accepted "
                    "invite refunds one credit (≤72h), so good targeting "
                    "stretches the pool."
                )
        return lines

    def _initiatives_html(self, esc) -> str:
        if not self.initiatives:
            return ""
        cards = ""
        for i in self.initiatives:
            delta = i.get("followers_delta")
            conv = i.get("conversion_pct")
            funnel = []
            if i.get("accepted_est") is not None:
                funnel.append(f"<b>{i['accepted_est']}</b> accepted")
            if i.get("pending_est"):
                funnel.append(f"<b>{i['pending_est']}</b> waiting")
            if i.get("declined"):
                funnel.append(f"<b>{i['declined']}</b> declined")
            stats = " · ".join(funnel)
            if conv is not None:
                stats += f" — <b>{conv}%</b> acceptance"
            followers = ""
            if i.get("followers_start") is not None:
                followers = f"<br>Page followers: {i['followers_start']} → <b>{i['followers_now']}</b> ({f'{delta:+d}' if delta is not None else '—'})"
            credits = ""
            if i.get("credits_left") is not None:
                pct = round(i["credits_left"] / i["monthly_cap"] * 100)
                credits = (
                    f"<br>Credits: <b>~{i['credits_left']}</b> of "
                    f"{i['monthly_cap']} left this month "
                    f'<span style="display:inline-block;width:80px;height:8px;'
                    'background:#e5e7eb;border-radius:4px;vertical-align:middle">'
                    f'<span style="display:block;width:{pct}%;height:8px;'
                    'background:#10b981;border-radius:4px"></span></span>'
                )
            cards += (
                '<div style="margin:8px 0;padding:10px;border:1px solid #e5e7eb;'
                'border-radius:8px">'
                f"<b>{esc(i.get('initiative') or i['event_type'])}</b> "
                f"<span style='color:#6b7280'>({esc(i['platform'])})</span><br>"
                f"{i['units']} invites sent &nbsp;→&nbsp; {stats}"
                f"{followers}{credits}</div>"
            )
        return (
            "<h3>Growth initiatives</h3>"
            '<p style="color:#6b7280;font-size:13px;margin:4px 0">'
            "LinkedIn refunds one invitation credit for every accepted "
            "invite (up to 72h) — high acceptance stretches the monthly "
            "pool. Credits renew on the 1st.</p>"
            f"{cards}"
        )

    def _pulse_takeaway(self) -> str:
        """One plain-English sentence summarising the platform pulse."""
        rows = self._platform_rows()
        if not rows:
            return ""
        top = max(rows, key=lambda kv: kv[1].get("engagement") or 0)
        name, p = top
        eng = p.get("engagement") or 0
        if eng <= 0:
            return ""
        mom = p.get("momentum_7d_engagement_pct")
        mom_s = f" and momentum is {mom:+.0f}% week-over-week" if isinstance(mom, int | float) and abs(mom) >= 50 else ""
        return f"{name.capitalize()} is your strongest channel this month ({eng} engagements{mom_s}) — weight tomorrow's effort there."

    def _recent_platform_sections(self) -> list[tuple[str, list[BriefPost]]]:
        """Platforms with recent posts — pulse order first, then alpha."""
        if not self.recent_posts_by_platform:
            return []
        pulse_names = [n for n, _ in self._platform_rows()]
        seen: set[str] = set()
        out: list[tuple[str, list[BriefPost]]] = []
        for name in pulse_names:
            posts = self.recent_posts_by_platform.get(name)
            if posts:
                out.append((name, posts))
                seen.add(name)
        for name in sorted(self.recent_posts_by_platform):
            if name not in seen and self.recent_posts_by_platform[name]:
                out.append((name, self.recent_posts_by_platform[name]))
        return out

    def _fmt_published(self, when: datetime | None, tz: ZoneInfo) -> str:
        if when is None:
            return "unknown time"
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return when.astimezone(tz).strftime("%a %d %b %Y %H:%M %Z")

    def _recent_posts_text(self, tz: ZoneInfo) -> list[str]:
        sections = self._recent_platform_sections()
        lines = ["RECENT POSTS & MEDIA (7 days)"]
        if not sections:
            lines.append("  No published posts in the last 7 days.")
            lines.append("")
            return lines
        for platform, posts in sections:
            lines.append(f"  {platform}:")
            for bp in posts:
                preview = bp.content_preview or "(no text)"
                bit = f'    - "{preview}" · {bp.id_prefix} · {self._fmt_published(bp.published_at, tz)}'
                if bp.platform_url:
                    bit += f" · {bp.platform_url}"
                lines.append(bit)
                if bp.pending_inbox:
                    lines.append("      ⌛ Draft in TikTok app inbox — finish in the app to go live")
                elif bp.missing_media:
                    lines.append("      ⚠ Missing media — every post must have correct media")
                elif bp.media:
                    parts: list[str] = []
                    for m in bp.media:
                        label = m.filename or ("image" if m.is_image else "media")
                        if m.is_image and m.url:
                            parts.append(f"[img] {m.url}")
                        elif m.url:
                            parts.append(f"▶ {label} ({m.url})")
                        else:
                            parts.append(f"▶ {label}")
                    lines.append("      media: " + "; ".join(parts))
        lines.append("")
        return lines

    def _recent_posts_html(self, tz: ZoneInfo, esc) -> str:
        sections = self._recent_platform_sections()
        if not sections:
            return "<h3>Recent posts &amp; media (7 days)</h3><p><i>No published posts in the last 7 days.</i></p>"

        blocks: list[str] = ["<h3>Recent posts &amp; media (7 days)</h3>"]
        for platform, posts in sections:
            blocks.append(f"<h4 style='margin:14px 0 6px'>{esc(platform)}</h4>")
            for bp in posts:
                preview = esc(bp.content_preview or "(no text)")
                when_s = esc(self._fmt_published(bp.published_at, tz))
                link = ""
                if bp.platform_url:
                    link = f' · <a href="{esc(bp.platform_url)}" style="color:#2563eb">view post</a>'
                media_html = self._media_tiles_html(bp, esc)
                warn = ""
                if bp.pending_inbox:
                    warn = "<div style='color:#0369a1;font-size:13px;margin-top:6px'>⌛ Draft in TikTok app inbox — finish in the app to go live</div>"
                elif bp.missing_media:
                    warn = "<div style='color:#b45309;font-size:13px;margin-top:6px'>⚠ Missing media — every post must have correct media</div>"
                blocks.append(
                    "<div style='margin:0 0 12px;padding:10px 12px;border:1px solid #e5e7eb;"
                    "border-radius:6px;background:#fafafa'>"
                    f"<div style='font-size:14px'><b>{preview}</b></div>"
                    f"<div style='color:#555;font-size:12px;margin-top:4px'>"
                    f"{esc(bp.id_prefix)} · {when_s}{link}</div>"
                    f"{media_html}{warn}</div>"
                )
        return "\n".join(blocks)

    @staticmethod
    def _media_tiles_html(bp: BriefPost, esc) -> str:
        if not bp.media:
            return ""
        tiles: list[str] = []
        for m in bp.media:
            if not m.url:
                continue
            url = esc(m.url)
            name = esc(m.filename or ("image" if m.is_image else "media"))
            if m.is_image:
                tiles.append(
                    f'<a href="{url}" style="display:inline-block;margin:4px 6px 0 0">'
                    f'<img src="{url}" alt="{name}" width="120" height="120" '
                    f'style="object-fit:cover;border-radius:4px;border:1px solid #ddd;'
                    f'display:block"/></a>'
                )
            else:
                tiles.append(
                    f'<a href="{url}" style="display:inline-block;width:120px;height:120px;'
                    f"margin:4px 6px 0 0;border-radius:4px;border:1px solid #ddd;"
                    f"background:#111;color:#fff;text-decoration:none;text-align:center;"
                    f'vertical-align:top">'
                    f'<span style="display:block;padding-top:36px;font-size:28px">▶</span>'
                    f'<span style="display:block;font-size:11px;padding:4px 6px;'
                    f'word-break:break-all">{name}</span></a>'
                )
        if not tiles:
            return ""
        return f"<div style='margin-top:8px'>{''.join(tiles)}</div>"

    @staticmethod
    @staticmethod
    def _metrics_partial(p: dict) -> bool:
        """True when a platform can't report per-post metrics for some
        accounts (e.g. LinkedIn member_postAnalytics_scope_missing) — any
        engagement-rate figure derived from partial counts is unreliable."""
        return any("scope_missing" in n for n in (p.get("platform_limits") or []))

    @classmethod
    def _bench_cell(cls, p: dict) -> str:
        """Human-readable ER-by-followers vs baseline for email tables."""
        if cls._metrics_partial(p):
            return "— (member metrics scope missing)"
        bench = p.get("benchmark") or {}
        verdict = (bench.get("verdict") or "").replace("_", " ")
        yours = bench.get("your_er_by_followers_pct")
        base = bench.get("benchmark_pct")
        if yours is not None and base is not None:
            return f"ER {yours}% vs {base}% ({verdict})"
        if verdict:
            return verdict
        # The comparison is gated on ≥50 followers — say so instead of
        # showing a dead "—" that reads like missing infrastructure.
        current = (p.get("follower_growth") or {}).get("current")
        if current is not None:
            return f"— (needs 50+ followers, has {current})"
        return "—"

    @classmethod
    def _er_str(cls, p: dict[str, Any]) -> str:
        er = p.get("avg_engagement_rate")
        if not isinstance(er, int | float):
            return "n/a"
        if (p.get("impressions") or 0) < 50:
            # A 1-engagement/7-impression platform would show "14.3%" —
            # precision the data doesn't support.
            return "low data"
        # Member-scoped platforms count engagement but not impressions —
        # the ratio is inflated (e.g. 72 eng / 227 imp = a fake 31.7%).
        suffix = " (partial)" if cls._metrics_partial(p) else ""
        return f"{er}%{suffix}"

    @staticmethod
    def _mom_str(p: dict[str, Any]) -> str:
        m = p.get("momentum_7d_engagement_pct")
        if isinstance(m, int | float):
            return f"{m:+}%"
        # No ratio (prior week was zero) — show the raw counts so the cell
        # still carries information instead of an unexplained "n/a".
        recent = p.get("engagement_7d") or 0
        prior = p.get("engagement_prev_7d") or 0
        if recent or prior:
            return f"{prior}→{recent}"
        return "—"

    @staticmethod
    def _best_window(p: dict[str, Any]) -> str:
        wd = p.get("best_weekday_athens")
        hr = p.get("best_hour_athens")
        weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        # Dead-night "best hour" buckets are scheduler artifacts (overnight
        # auto-posts), not audience activity — don't surface them as advice.
        if wd and hr and wd[1] > 0 and hr[1] > 0 and not (0 <= hr[0] <= 5):
            return f"{weekdays[wd[0]]} {hr[0]:02d}:00"
        return "baseline"


def _preview_text(text: str | None, limit: int = _CONTENT_PREVIEW_CHARS) -> str:
    """Collapse whitespace and truncate for email previews."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 1)].rstrip() + "…"


def _is_image_asset(mime_type: str | None, filename: str | None) -> bool:
    if mime_type and mime_type.lower().startswith("image/"):
        return True
    if filename:
        lower = filename.lower()
        return lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".bmp"))
    return False


def _brief_media_url(asset: MediaAsset) -> str | None:
    """Prefer absolute public_url; else build via publishing._media_public_url."""
    pub = (asset.public_url or "").strip()
    if pub.startswith("http://") or pub.startswith("https://"):
        return pub
    if asset.storage_path:
        return _media_public_url(asset.storage_path)
    return None


def _brief_media_from_assets(
    media_ids: list[UUID] | None,
    assets_by_id: dict[UUID, MediaAsset],
) -> list[BriefMedia]:
    """Resolve MediaAssets in post.media_ids order into BriefMedia with URLs."""
    out: list[BriefMedia] = []
    for mid in media_ids or []:
        asset = assets_by_id.get(mid)
        if not asset:
            continue
        url = _brief_media_url(asset)
        if not url:
            continue
        out.append(
            BriefMedia(
                filename=asset.filename,
                mime_type=asset.mime_type,
                url=url,
                is_image=_is_image_asset(asset.mime_type, asset.filename),
            )
        )
    return out


def _rule_actions(insights: dict[str, Any]) -> list[str]:
    """Fallback: the insights engine's own recommendations, priority-ordered.

    ``data_gap`` recommendations ("twitter data collection issue: HTTP 401")
    are diagnostics, not schedulable playbook actions — they already render
    in the brief's per-platform data-warning lines and would only produce
    unschedulable automation-plan entries, so they're excluded here.
    """
    rank = {"high": 0, "medium": 1, "low": 2}
    recs = sorted(
        (r for r in (insights.get("recommendations") or []) if r.get("type") != "data_gap"),
        key=lambda r: rank.get(r.get("priority", "low"), 3),
    )
    return [r["text"] for r in recs[:_MAX_ACTIONS] if r.get("text")]


def _compact_insights(insights: dict[str, Any]) -> dict[str, Any]:
    """Shrink the insights payload to what the LLM needs for the prompt."""
    platforms = {}
    for name, p in (insights.get("platforms") or {}).items():
        best_hour = p.get("best_hour_athens")
        best_hour_sample = p.get("best_hour_sample") or 0
        # Dead-night buckets (00:00–05:59 Athens) are usually an artifact of
        # the scheduler's own overnight posts accumulating engagement, not an
        # audience signal. Withheld from the prompt so the model falls back
        # to the platform's published baseline window instead of parroting a
        # 02:00 "best time".
        if best_hour and 0 <= best_hour[0] <= 5:
            best_hour = None
        platforms[name] = {
            "posts": p.get("posts"),
            "impressions": p.get("impressions"),
            "engagement": p.get("engagement"),
            "avg_engagement_rate": p.get("avg_engagement_rate"),
            "momentum_7d_engagement_pct": p.get("momentum_7d_engagement_pct"),
            "momentum_7d_impressions_pct": p.get("momentum_7d_impressions_pct"),
            "benchmark_verdict": (p.get("benchmark") or {}).get("verdict"),
            "followers": (p.get("follower_growth") or {}).get("current"),
            "best_weekday_athens": p.get("best_weekday_athens"),
            "best_hour_athens": best_hour,
            "best_hour_sample": best_hour_sample,
            "media_avg_er": p.get("media_avg_er"),
            "text_avg_er": p.get("text_avg_er"),
            "confidence": p.get("confidence"),
            "data_warnings": p.get("data_warnings"),
        }
    return {
        "window_days": insights.get("window_days"),
        "platforms": platforms,
        "recommendations": insights.get("recommendations"),
    }


_ACTION_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s*(.+?)\s*$")


def _action_entry(a: Any) -> str:
    """Turn one structured action (str/number or dict) into its text."""
    if isinstance(a, str | int | float):
        return str(a).strip()
    if isinstance(a, dict):
        # {"action": ...} objects — or unknown schema, then the longest
        # string field (the likeliest candidate for the instruction text).
        body = str(
            a.get("action") or a.get("text") or a.get("instruction") or max((str(v).strip() for v in a.values() if isinstance(v, str)), key=len, default="")
        ).strip()
        # {"platform", "time", "format", "reason"} replies lose their
        # routing fields when flattened to body text — recompose them into
        # the "Platform - HH:MM - Format - reason" shape the playbook
        # parser understands so platform/time aren't dropped.
        lead = " - ".join(str(a[k]).strip() for k in ("platform", "time", "format") if a.get(k))
        return f"{lead} - {body}" if lead else body
    return ""


def _finalize_actions(candidates: list[str]) -> list[str]:
    """Shared normalize -> drop short -> drop near-duplicates -> cap.

    Every parse path (numbered lines, JSON array, {"actions": [...]}) goes
    through here so a model repeating an action can't schedule it twice.
    """
    from app.services.duplicate_detector import is_duplicate

    actions: list[str] = []
    for raw in candidates:
        action = str(raw or "").strip().strip('"').strip()
        if len(action) <= 15:
            continue
        # The model sometimes emits the same action twice with a slightly
        # different tail ("…again"). Drop near-duplicates.
        if any(is_duplicate(action, seen, threshold=0.85) for seen in actions):
            continue
        actions.append(action)
        if len(actions) >= _MAX_ACTIONS:
            break
    return actions


def _parse_actions(text: str) -> list[str]:
    """Pull numbered/bulleted action lines out of the model's reply."""
    # Thinking models leak "</think>" residue before the answer; providers may
    # wrap the list in a markdown fence or reply with a JSON array of strings
    # or {"action": ...} objects — handle those before line matching.
    stripped = text.strip()
    if "</think>" in stripped:
        stripped = stripped.split("</think>", 1)[-1].strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```\w*\n?|\n?```$", "", stripped).strip()
    if stripped.startswith(("[", "{")):
        parsed: Any = None
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            # Models sometimes answer with a Python-repr list (single-quoted
            # dicts) instead of strict JSON — literal_eval covers that.
            try:
                parsed = ast.literal_eval(stripped)
            except (ValueError, TypeError, SyntaxError):
                parsed = None
        if isinstance(parsed, dict):
            parsed = parsed.get("actions")
        if isinstance(parsed, list):
            entries = _finalize_actions([_action_entry(a) for a in parsed])
            if entries:
                return entries

    lines = []
    for line in stripped.splitlines():
        m = _ACTION_LINE.match(line)
        if m:
            lines.append(m.group(1))
    return _finalize_actions(lines)


async def _llm_actions(
    db: AsyncSession,
    team_id,
    insights: dict[str, Any],
    digest: DigestReport,
) -> list[str] | None:
    from app.services.company_brain import recall_cited
    from app.services.inference import call_inference

    # Company-brain recall — pull the most relevant past-day journals so the
    # strategist sees what actually happened recently, not just the metrics.
    # Cited recall keeps each memory's date; the gap string names WHY
    # evidence is missing instead of silently looking like "nothing happened".
    recalled = await recall_cited(
        team_id,
        "daily journal publish outcomes follower growth failures",
        n_results=4,
    )
    learnings_block = ""
    if recalled["hits"]:
        learnings_block = (
            "\nRecent outcomes from the company journal (use them — avoid "
            "repeating what failed, build on what grew):\n"
            + "\n".join(f"- [{h.get('day') or h.get('kind') or 'undated'}] {h['text'][:400]}" for h in recalled["hits"])
            + "\n"
        )
    elif recalled.get("gap"):
        learnings_block = f"\nCompany journal recall: {recalled['gap']} — decide from today's metrics only; do not assume a history that isn't there.\n"

    prompt = (
        "You are the social media strategist for Cloudless (cloudless.gr — "
        "managed cloud hosting, Cloudflare, fast websites; LinkedIn is the "
        "primary channel, Instagram/Facebook/Threads secondary).\n\n"
        f"{learnings_block}"
        "Here is today's data (last-24h digest + 30-day insights):\n"
        f"```json\n{json.dumps(_compact_insights(insights), default=str)}\n```\n"
        f"Last 24h: impressions {digest.impressions_24h}, "
        f"engagement {digest.engagement_24h}.\n\n"
        f"Write {_MAX_ACTIONS} concrete actions for tomorrow as a numbered "
        "list, in chronological order. Write like a friendly strategist "
        "talking to a busy business owner — plain English, warm but direct, "
        "no jargon or abbreviations (say 'engagement rate' not 'ER', say "
        "'week-over-week growth' not 'momentum'). Every action MUST "
        "explicitly state: the platform name, the Athens time as HH:MM, the "
        "format (text / image / carousel / video), and one concrete reason "
        "grounded in the numbers. Channel strategy: LinkedIn is the revenue "
        "channel — its actions should funnel readers toward Cloudless "
        "services or the free audit, not chase platform payouts. Instagram "
        "is the growth bet — its KPI is follower growth toward monetization "
        "gates, so prefer formats that follow/convert. TikTok gets "
        "repurposed content only (reuse a proven post, no original effort). "
        "Facebook and X are deprioritized — at most one action between "
        "them. Instagram cannot publish text-only posts "
        "— for Instagram always specify image or carousel. TikTok needs "
        "video. Do not repeat the same platform+time "
        "action twice — stagger same-platform actions by at least 60 "
        "minutes. Never recommend posting between 00:00–06:00 Athens "
        "— overnight 'best hours' are scheduler artifacts, not audience "
        "activity; prefer the platform baseline windows instead. "
        "No preamble, no closing remarks — only the numbered list."
    )
    try:
        # Hard bound: a wedged DMR backend accepts the request but never
        # answers — the shared client's 300s timeout plus heal/retry passes
        # can stall the report far past the daily window. Give the LLM a
        # bounded slice; on timeout the report ships rule-based actions.
        resp = await asyncio.wait_for(
            call_inference(
                prompt,
                provider_name="dmr",
                db=db,
                team_id=team_id,
                max_tokens=600,
                allow_fallback=True,
            ),
            timeout=240,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Strategy report inference failed: %s", exc)
        return None

    text = (resp or {}).get("text") or (resp or {}).get("response") or ""
    if not isinstance(text, str) or not text.strip():
        # Structured-output providers return a dict without text/response —
        # the strategy reply comes back as {"actions": ...} (a list, or a
        # string holding the numbered list), content-gen as {"content": ...}.
        payload = (resp or {}).get("actions") if isinstance(resp, dict) else None
        if isinstance(payload, list):
            actions = _finalize_actions([_action_entry(a) for a in payload])
            if not actions:
                logger.warning(
                    "Strategy LLM actions list had no usable entries: %.300s",
                    json.dumps(payload, default=str),
                )
            return actions or None
        text = (payload if isinstance(payload, str) else "") or str((resp or {}).get("content") or "")
        if not text.strip():
            logger.warning(
                "Strategy LLM reply had no text (keys=%s)",
                sorted((resp or {}).keys()) if isinstance(resp, dict) else type(resp),
            )
            return None
    actions = _parse_actions(text)
    if not actions:
        # The provider call succeeded but nothing parsed — keep the raw
        # reply so cold-start/format misses are diagnosable after the fact.
        logger.warning(
            "Strategy LLM reply produced no actions (provider=%s): %.300s",
            (resp or {}).get("provider"),
            text,
        )
        return None
    return actions


async def _load_recent_posts_by_platform(
    db: AsyncSession,
    team_id: UUID,
    *,
    days: int = _RECENT_POSTS_DAYS,
    max_per_platform: int = _MAX_POSTS_PER_PLATFORM,
) -> dict[str, list[BriefPost]]:
    """Published posts in the last N days, grouped by target platform."""
    since = datetime.now(UTC) - timedelta(days=days)
    result = await db.execute(
        select(Post)
        .where(
            Post.team_id == team_id,
            Post.status == PostStatus.PUBLISHED,
            Post.published_at.is_not(None),
            Post.published_at >= since,
        )
        .options(
            selectinload(Post.targets).selectinload(PostTarget.social_account),
        )
        .order_by(Post.published_at.desc())
    )
    posts = list(result.scalars().unique().all())

    all_ids: list[UUID] = []
    for post in posts:
        all_ids.extend(post.media_ids or [])
    assets_by_id: dict[UUID, MediaAsset] = {}
    if all_ids:
        assets = (await db.execute(select(MediaAsset).where(MediaAsset.id.in_(all_ids)))).scalars().all()
        assets_by_id = {a.id: a for a in assets}

    by_platform: dict[str, list[BriefPost]] = {}
    for post in posts:
        media = _brief_media_from_assets(post.media_ids, assets_by_id)
        missing = len(media) == 0
        preview = _preview_text(post.content_text)
        for target in post.targets or []:
            account = target.social_account
            platform = (account.platform if account else None) or ""
            if not platform:
                continue
            # Only include successfully published targets (skip failed/pending).
            if (target.status or "published") != "published":
                continue
            # TikTok MEDIA_UPLOAD stores a publish_id (v_inbox_file~/p_pub_…)
            # — the draft is in the app inbox, not live. Label, don't hide.
            pending_inbox = platform == "tiktok" and is_tiktok_publish_id(target.platform_post_id)
            bucket = by_platform.setdefault(platform, [])
            if len(bucket) >= max_per_platform:
                continue
            bucket.append(
                BriefPost(
                    post_id=str(post.id),
                    content_preview=preview,
                    published_at=target.published_at or post.published_at,
                    platform_url=target.platform_url,
                    media=list(media),
                    # Missing media is only a defect where the platform
                    # requires it — text/link posts elsewhere are valid.
                    missing_media=missing and platform in _MEDIA_REQUIRED_PLATFORMS,
                    pending_inbox=pending_inbox,
                )
            )
    return by_platform


async def _load_pillar_coverage(db: AsyncSession, team_id: UUID, *, days: int = 30) -> list[dict[str, Any]]:
    """Posts per content pillar over the window — 3P coverage health."""
    from app.models.content import Pillar

    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await db.execute(
            select(Pillar, func.count(Post.id))
            .outerjoin(
                Post,
                (Post.pillar_id == Pillar.id) & (Post.created_at >= since),
            )
            .where(Pillar.team_id == team_id)
            .group_by(Pillar.id)
            .order_by(Pillar.sort_order)
        )
    ).all()
    return [{"name": p.name, "posts": n} for p, n in rows]


def _messaging_channel_label(
    platform: str,
    account_type: str,
    username: str | None,
    display_name: str | None,
    account_id: str | None,
    meta: dict[str, Any] | None,
) -> str | None:
    """Label a connected messaging channel, or None for non-messaging rows."""
    if platform in ("whatsapp", "telegram", "messenger"):
        return f"{platform} {account_type}"
    if platform == "facebook" and account_type == "page" and isinstance(meta, dict) and (meta.get("messenger_setup") or {}).get("subscribed"):
        # username/display_name are nullable — fall back to the Page ID.
        page_name = username or display_name or account_id
        return f"messenger ({page_name} page)"
    return None


async def build_strategy_report(
    db: AsyncSession,
    *,
    team: Team,
    insight_days: int = 30,
    use_llm: bool = True,
) -> StrategyReport:
    settings = get_settings()
    tz_name = settings.APP_TIMEZONE or "Europe/Athens"
    digest = await build_daily_digest(db, team=team, days=1)
    insights = await build_team_insights(db, team.id, days=insight_days)
    recent = await _load_recent_posts_by_platform(db, team.id)
    pillar_coverage = await _load_pillar_coverage(db, team.id, days=insight_days)

    # Messaging-only channels get an explicit note so their absence from
    # the pulse doesn't look like a disconnect. Facebook Pages count when
    # Messenger is configured on them (meta_data.messenger_setup.subscribed).
    from app.models.social_account import SocialAccount

    channel_rows = (
        await db.execute(
            select(
                SocialAccount.platform,
                SocialAccount.account_type,
                SocialAccount.username,
                SocialAccount.display_name,
                SocialAccount.account_id,
                SocialAccount.meta_data,
            ).where(
                SocialAccount.team_id == team.id,
                SocialAccount.status == "active",
                SocialAccount.platform.in_(["whatsapp", "telegram", "messenger", "facebook"]),
            )
        )
    ).all()
    messaging_channels = [
        label
        for p, t, username, display_name, account_id, meta in channel_rows
        if (label := _messaging_channel_label(p, t, username, display_name, account_id, meta))
    ]

    from app.services.growth_initiatives import initiative_summary

    initiatives = await initiative_summary(db, team.id)

    report = StrategyReport(
        generated_at=datetime.now(UTC),
        timezone=tz_name,
        team_name=team.name or "SocialAuto",
        insights=insights,
        digest=digest,
        recent_posts_by_platform=recent,
        initiatives=initiatives,
        pillar_coverage=pillar_coverage,
        messaging_channels=messaging_channels,
    )

    actions = await _llm_actions(db, team.id, insights, digest) if use_llm else None
    if actions:
        report.actions = actions
        report.llm_used = True
    else:
        report.actions = _rule_actions(insights)
    return report


async def email_strategy_report(report: StrategyReport) -> StrategyReport:
    settings = get_settings()
    if not (settings.DIGEST_EMAIL_TO or "").strip():
        report.email_error = "DIGEST_EMAIL_TO not set"
        return report
    try:
        await send_email(
            subject=report.subject(),
            text_body=report.to_text(),
            html_body=report.to_html(),
        )
        report.emailed = True
    except Exception as exc:  # noqa: BLE001
        report.email_error = str(exc) or repr(exc)
        logger.exception("Failed to email strategy report")
    return report


async def _email_strategy_report_deduped(
    report: StrategyReport, team: Team, dedupe_report: str | None
) -> StrategyReport:
    """Send gate shared with the notebook lane: ``dedupe_report`` names the
    report (e.g. ``daily_strategy_brief``) so a code-path fallback or a
    concurrent run can't re-email a team a sibling already delivered.
    Fail-open on Redis errors — the run-level locks are the primary guard."""
    if not dedupe_report:
        return await email_strategy_report(report)
    from app.services import report_dedupe as rd

    r = rd.redis_client()
    claim_key = rd.team_claim_key(team.id)
    if not rd.claim_report_send(r, dedupe_report, claim_key):
        report.email_error = "already delivered today"
        return report
    report = await email_strategy_report(report)
    if not report.emailed:
        rd.release_report_send(r, dedupe_report, claim_key)
    return report


async def run_strategy_report_for_all_teams(
    db: AsyncSession,
    *,
    insight_days: int = 30,
    send: bool = True,
    execute: bool = True,
    dedupe_report: str | None = None,
) -> list[dict[str, Any]]:
    """Daily entry point: build → execute playbook (schedule tomorrow's
    posts) → email. The executor runs BEFORE the email so the brief shows
    what was actually queued — same flow as the monetization report."""
    from app.models.social_account import SocialAccount

    teams = (await db.execute(select(Team))).scalars().all()
    results: list[dict[str, Any]] = []
    for team in teams:
        # Cheap gate first — teams with no active accounts can't produce a
        # usable brief, so skip the digest/insights/LLM work entirely (test
        # and E2E teams otherwise burn a model call each every morning).
        connected = await db.scalar(
            select(func.count(SocialAccount.id)).where(
                SocialAccount.team_id == team.id,
                SocialAccount.status == "active",
            )
        )
        if not connected:
            results.append(
                {
                    "team_name": team.name or "SocialAuto",
                    "actions": [],
                    "llm_used": False,
                    "emailed": False,
                    "email_error": "skipped empty team",
                }
            )
            continue
        report = await build_strategy_report(db, team=team, insight_days=insight_days)
        # Same skip rule as the ops digest: no accounts + no impressions = test team.
        active = report.digest is not None and (report.digest.overview.get("connected_accounts", 0) > 0 or report.digest.impressions_24h > 0)
        if active and execute:
            await execute_report_actions(db, team, report)
        if active and send:
            report = await _email_strategy_report_deduped(report, team, dedupe_report)
        elif not active:
            report.email_error = "skipped empty team"
        results.append(
            {
                "team_name": report.team_name,
                "actions": report.actions,
                "scheduled": report.scheduled,
                "llm_used": report.llm_used,
                "emailed": report.emailed,
                "email_error": report.email_error,
            }
        )
    return results
