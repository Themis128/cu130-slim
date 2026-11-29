"""Daily sidecar/browser-automation landscape audit.

Re-checks the tracked candidate repos (stars, archived, last push, license)
plus a small GitHub search sweep for new entrants, then creates-or-updates
the rolling "Sidecar Landscape Audit" note in the Nextcloud Notes app.

The note carries an HTML-comment state block so each run can report deltas
("new since yesterday") instead of only absolute numbers. Prints a compact
human report to stdout and a final JSON line ``{"status": ..., "deltas":
[...]}`` for the Celery wrapper.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402

logger = logging.getLogger("sidecar_landscape_audit")

NOTE_TITLE = "Sidecar Landscape Audit"
NOTE_CATEGORY = "Ops"
STATE_RE = re.compile(r"<!--\s*sidecar-landscape-state\s*(\{.*?\})\s*-->", re.S)

GH_API = "https://api.github.com"
GH_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "socialauto-sidecar-audit/1.0",
}

# Tracked candidates from the 2026-11 landscape audit. `slot` = where it
# would slot into the cu130-slim stack if adopted.
TRACKED: dict[str, dict[str, str]] = {
    "rebrowser/rebrowser-patches": {
        "slot": "stealth fallback layer",
        "role": "Playwright/Puppeteer patches fixing the Runtime.enable CDP leak — same class as patchright; rebrowser-playwright-python is a drop-in fork",
    },
    "daijro/camoufox": {
        "slot": "IG/X sidecar candidate",
        "role": (
            "Firefox-based anti-detect browser — different engine/fingerprint, "
            "may hold sessions where Chromium gets flagged (IG AYMH chooser, X verify_code)"
        ),
    },
    "browserless/browserless": {
        "slot": "reference only",
        "role": (
            "browser-as-a-service Docker sidecar — equivalent to our bridge minus "
            "stealth/noVNC; noVNC manual-recovery path is load-bearing, "
            "reference for session/queue design"
        ),
    },
    "almeidapaulopt/tsdproxy": {
        "slot": "nice-to-have",
        "role": "label-based Tailscale proxy for Docker — stable tailnet HTTPS names for sidecars; cloudflared already fronts the stack",
    },
    "browser-use/browser-use": {
        "slot": "auto-heal upgrade candidate",
        "role": "LLM-driven browser agent — could drive recovery flows needing judgment; heavyweight, revisit if manual session rescue becomes frequent",
    },
    "CloakHQ/CloakBrowser": {
        "slot": "evaluate only if bans recur",
        "role": "stealth Chromium fork — same slot as patchright/rebrowser",
    },
    "jo-inc/camofox-browser": {
        "slot": "evaluate only if bans recur",
        "role": "stealth Chromium fork (camoufox family)",
    },
}

# New-entrant discovery queries. Results are eyeballed, not auto-adopted.
SEARCH_QUERIES = [
    "browser automation sidecar",
    "playwright stealth antidetect",
    "anti-detect browser automation",
]

SEARCH_EXCLUDE = re.compile(
    r"(k8s|kubernetes|sidecar-injector|nightscout|rollup|mongo|domain|health|"
    r"service.?mesh|istio|linkerd|envoy|knative|dapr)",
    re.I,
)

STALE_DAYS = 120
NEW_CANDIDATE_MIN_STARS = 1000


def _gh_get(client: httpx.Client, path: str, **params) -> dict | None:
    try:
        r = client.get(f"{GH_API}{path}", params=params, headers=GH_HEADERS, timeout=20)
        if r.status_code != 200:
            logger.warning("github %s -> %s", path, r.status_code)
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("github %s failed: %s", path, exc)
        return None


def _days_since(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(UTC) - dt).days


def _fmt_stars(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def collect_tracked(client: httpx.Client) -> tuple[list[dict], list[str]]:
    rows: list[dict] = []
    deltas: list[str] = []
    for repo, meta in TRACKED.items():
        data = _gh_get(client, f"/repos/{repo}")
        if not data:
            rows.append({"repo": repo, **meta, "error": "fetch failed"})
            continue
        stars = data.get("stargazers_count", 0)
        archived = bool(data.get("archived"))
        idle = _days_since(data.get("pushed_at"))
        lic = (data.get("license") or {}).get("spdx_id") or "none"
        rows.append(
            {
                "repo": repo,
                "stars": stars,
                "archived": archived,
                "idle_days": idle,
                "license": lic,
                "pushed_at": data.get("pushed_at"),
                "description": (data.get("description") or "")[:160],
                **meta,
            }
        )
        if archived:
            deltas.append(f"{repo} is now ARCHIVED — drop or replace in the watch list")
        elif idle is not None and idle > STALE_DAYS:
            deltas.append(f"{repo} stale: no push in {idle}d (> {STALE_DAYS}d)")
    return rows, deltas


def discover_new(client: httpx.Client, seen: set[str]) -> tuple[list[dict], list[str]]:
    found: dict[str, dict] = {}
    for q in SEARCH_QUERIES:
        data = _gh_get(
            client,
            "/search/repositories",
            q=f"{q} pushed:>2025-06-01",
            sort="stars",
            order="desc",
            per_page=10,
        )
        for item in (data or {}).get("items", []):
            full = item.get("full_name", "")
            if not full or full in TRACKED or full in seen or full in found:
                continue
            blob = f"{full} {item.get('description') or ''} {item.get('topics') or []}"
            if item.get("fork") or SEARCH_EXCLUDE.search(blob):
                continue
            stars = item.get("stargazers_count", 0)
            if stars < NEW_CANDIDATE_MIN_STARS:
                continue
            found[full] = {
                "repo": full,
                "stars": stars,
                "idle_days": _days_since(item.get("pushed_at")),
                "description": (item.get("description") or "")[:160],
                "url": item.get("html_url", ""),
            }
    rows = sorted(found.values(), key=lambda r: -r["stars"])[:8]
    deltas = [
        f"new candidate above {_fmt_stars(NEW_CANDIDATE_MIN_STARS)}★: {r['repo']} ({_fmt_stars(r['stars'])}★)"
        for r in rows
    ]
    return rows, deltas


def _nextcloud_base() -> str:
    base = (settings.NEXTCLOUD_BASE_URL or "").strip().rstrip("/")
    if not base and "/remote.php" in (settings.NEXTCLOUD_DAV_URL or ""):
        base = settings.NEXTCLOUD_DAV_URL.split("/remote.php")[0].rstrip("/")
    return base


def _note_client() -> httpx.Client | None:
    base = _nextcloud_base()
    user = (settings.NEXTCLOUD_USERNAME or "").strip()
    pw = (settings.NEXTCLOUD_APP_PASSWORD or "").strip()
    if not base or not user or not pw:
        return None
    return httpx.Client(
        base_url=base,
        auth=(user, pw),
        timeout=25.0,
        headers={"User-Agent": "socialauto-sidecar-audit/1.0"},
    )


def read_note(client: httpx.Client) -> tuple[str | None, str | None]:
    """Return (note_id, content) for the audit note, or (None, None)."""
    api = "/index.php/apps/notes/api/v1/notes"
    r = client.get(api)
    if r.status_code != 200:
        return None, None
    note_id = None
    for note in r.json():
        if note.get("title") == NOTE_TITLE:
            note_id = note.get("id")
            break
    if note_id is None:
        return None, None
    r = client.get(f"{api}/{note_id}")
    if r.status_code != 200:
        return note_id, None
    return note_id, r.json().get("content", "")


def write_note(client: httpx.Client, content: str) -> bool:
    api = "/index.php/apps/notes/api/v1/notes"
    r = client.get(api)
    note_id = None
    if r.status_code == 200:
        for note in r.json():
            if note.get("title") == NOTE_TITLE:
                note_id = note.get("id")
                break
    if note_id is not None:
        r = client.put(f"{api}/{note_id}", json={"content": content, "category": NOTE_CATEGORY})
    else:
        r = client.post(api, json={"title": NOTE_TITLE, "content": content, "category": NOTE_CATEGORY})
    return r.status_code in (200, 201)


def _state_from_note(content: str | None) -> dict:
    if not content:
        return {}
    m = STATE_RE.search(content)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


def render_note(
    day: str,
    tracked: list[dict],
    new_candidates: list[dict],
    deltas: list[str],
    state: dict,
) -> str:
    lines = [
        f"# Sidecar landscape audit — {day}",
        "",
        "Source: GitHub repo metadata + search sweep (`browser automation sidecar`, "
        "`playwright stealth antidetect`, `anti-detect browser automation`), evaluated "
        "against the cu130-slim stack (patchright bridge 9223, LinkedIn/FB/TikTok/"
        "Messenger sidecars, session healer). Refreshed daily by "
        "`sidecar_landscape_audit` — do not hand-edit; edits are overwritten.",
        "",
    ]
    if deltas:
        lines += ["## Deltas since last audit", ""]
        lines += [f"- {d}" for d in deltas]
        lines.append("")
    else:
        lines += ["## Deltas since last audit", "", "- none — all tracked repos healthy, no new entrants above threshold", ""]

    lines += ["## Candidates worth tracking", ""]
    for r in tracked:
        if r.get("error"):
            lines.append(f"- **{r['repo']}** — fetch failed")
            continue
        flags = []
        if r["archived"]:
            flags.append("ARCHIVED")
        if r.get("idle_days") is not None and r["idle_days"] > STALE_DAYS:
            flags.append(f"stale {r['idle_days']}d")
        flag = f" ⚠ {'; '.join(flags)}" if flags else ""
        lines.append(
            f"- **{r['repo']}** ({_fmt_stars(r['stars'])}★, {r['license']}, "
            f"pushed {r.get('idle_days', '?')}d ago){flag} — {r['role']}. "
            f"Slot: {r['slot']}."
        )
    lines.append("")

    lines += ["## New entrants (search sweep)", ""]
    if new_candidates:
        lines.append("Auto-filtered: not tracked, not a fork, no k8s/blockchain/domain noise, "
                     f"≥{_fmt_stars(NEW_CANDIDATE_MIN_STARS)}★, pushed since 2025-06. Eyeball before adopting:")
        lines.append("")
        for r in new_candidates:
            lines.append(f"- [{r['repo']}]({r['url']}) — {_fmt_stars(r['stars'])}★, "
                         f"idle {r.get('idle_days', '?')}d — {r['description']}")
    else:
        lines.append("- none above threshold")
    lines.append("")

    lines += [
        "## Verdict",
        "",
        "No drop-in adoption. Concrete autonomy gains come from our own sync/heal code "
        "(nextcloud_sync Tables+Deck, session_healer sweep, sidecar circuit breakers). "
        "Re-evaluate camoufox if IG/X sessions keep dying after user-gated logins "
        "complete. browser-use stays on the revisit list if manual session rescue "
        "becomes frequent.",
        "",
        "Rejected (stable): mongo-k8s-sidecar, kube-sidecar-injector, m3, rollup-boost, "
        "share2nightscout (k8s/blockchain/domain-specific), minio/sidekick (archived), "
        "n8n-nodes-browserless (only matters if browserless is adopted).",
        "",
    ]

    seen = sorted(set(TRACKED) | {r["repo"] for r in new_candidates})
    state = {"seen": seen, "day": day}
    lines.append(f"<!-- sidecar-landscape-state {json.dumps(state)} -->")
    return "\n".join(lines)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    day = datetime.now(UTC).strftime("%Y-%m-%d")

    nc = _note_client()
    prev_content = None
    prev_state: dict = {}
    if nc is not None:
        try:
            _, prev_content = read_note(nc)
            prev_state = _state_from_note(prev_content)
        except Exception as exc:  # noqa: BLE001
            logger.warning("note read failed: %s", exc)

    seen = set(prev_state.get("seen", []))
    deltas: list[str] = []

    with httpx.Client(timeout=25.0) as gh:
        tracked, track_deltas = collect_tracked(gh)
        new_candidates, new_deltas = discover_new(gh, seen)
    deltas += track_deltas + new_deltas

    note = render_note(day, tracked, new_candidates, deltas, prev_state)
    note_ok = False
    if nc is not None:
        try:
            note_ok = write_note(nc, note)
        except Exception as exc:  # noqa: BLE001
            logger.warning("note write failed: %s", exc)
        finally:
            nc.close()

    report = {
        "status": "ok" if note_ok or nc is None else "note-write-failed",
        "note": NOTE_TITLE if note_ok else None,
        "deltas": deltas,
        "tracked": len(tracked),
        "new_candidates": len(new_candidates),
    }
    print("\n".join(lines for lines in note.splitlines() if lines.startswith(("#", "##", "- ⚠"))))
    print("RESULT_JSON " + json.dumps(report))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
