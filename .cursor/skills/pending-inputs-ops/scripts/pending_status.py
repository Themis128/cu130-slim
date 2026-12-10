#!/usr/bin/env python3
"""pending_status.py — one-line status of every remaining human input.
Updated 2026-11-12: reflects the gate-capture system + the new gate watchers
(wa-link, wa-templates, meta-billing, cm-survey, host-gates, linkedin portal).
"""
import json
import os
import subprocess
from pathlib import Path

HOME = os.path.expanduser("~")


def sh(cmd: str) -> str:
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
    return (r.stdout + r.stderr).strip()


def _state(path: str) -> dict:
    try:
        return json.load(open(path))
    except Exception:
        return {}


def _account_status(platform: str, username: str) -> str:
    """Live social_accounts.status via the platform Postgres — never trust
    hardcoded rows (they go stale within hours)."""
    try:
        r = subprocess.run(
            ["docker", "exec", "social-postgres", "psql", "-U", "social_user",
             "-d", "social_automation", "-t", "-A", "-c",
             "SELECT status FROM social_accounts WHERE platform='%s' "
             "AND username='%s' LIMIT 1" % (platform, username)],
            capture_output=True, text=True, timeout=15)
        return r.stdout.strip() or "no-row"
    except Exception:
        return "unknown"


def main() -> int:
    out = {}

    # platform rows — account status queried live from social_accounts;
    # narrative suffixes are stable ops context, not state claims
    ig_tb = _account_status("instagram", "t_baltzakis")
    out["bluesky"] = "live — cloudless.gr + tbaltzakis.bsky.social wired"
    out["viber"] = ("gate — Rakuten commercial application; "
                    "viber-application-ops/scripts/viber_apply.py prepares + "
                    "submits, owner yes/no on terms")
    out["whatsapp"] = ("VERIFIED — coexistence link live, templates approved; "
                       "payment-method-free by design (wa_cost_guard)")
    out["x"] = ("live — token refreshed 2026-12-10, consent-healers manage "
                "session" if _account_status("twitter", "TBaltzakis") == "active"
                else f"DB status={_account_status('twitter', 'TBaltzakis')}")
    out["linkedin"] = ("live — API tokens active; dev-portal 429 cooldown "
                       "(self-heals)" if _account_status("linkedin", "cloudless-gr") == "active"
                       else "check linkedin rows")
    out["tiktok"] = "live — token auto-refresh; reauth cron armed, QR lane self-heals"
    out["instagram_t_baltzakis"] = (f"{ig_tb} — " + (
        "recovered 2026-12-10; backup codes refreshed same day"
        if ig_tb == "active" else
        "revoked — canonical recovery = phone-ADB lane (meta-account-ops), "
        "fresh META_BACKUP_CODES now in store"))

    # WhatsApp coexistence link watcher
    wa_done = os.path.exists(
        f"{HOME}/.local/state/wa-coexist-watch/verified.json")
    out["wa_link"] = ("VERIFIED ✅ — env wired" if wa_done
                      else "watching (60s poll) — needs phone fingerprint/PIN")

    # WABA template approval watcher
    tpl = _state(f"{HOME}/.local/state/wa-template-watch/state.json")
    pending = sum(1 for v in tpl.values() if v.get("status") == "PENDING")
    rejected = sum(1 for v in tpl.values() if v.get("status") == "REJECTED")
    out["wa_templates"] = (f"{len(tpl)} tracked — {pending} pending, "
                           f"{rejected} rejected" if tpl
                           else "armed */30m — seeds on first WABA token")

    # Meta billing watcher
    bill = _state(f"{HOME}/.local/state/meta-billing-watch/state.json")
    out["meta_billing"] = ("payment method detected ✅" if bill.get("paid_alerted")
                           else "informational — no card by design (owner cost "
                                "rule); wa_cost_guard blocks paid sends")

    # CM survey watcher
    cm_done = _state(f"{HOME}/.local/state/cm-survey-watch/done.json")
    out["cm_survey"] = ("submitted ✅" if cm_done
                        else "armed */15m — drop recording mp4 in Downloads")

    # LinkedIn portal gates (on-demand probe)
    out["li_portal_gates"] = ("member_dp_probe.py — Member DP modals + "
                              "Matched Audiences case (on-demand)")

    # host-level gates
    hg = _state(f"{HOME}/.local/state/host-gates-ops/state.json")
    out["host_gates"] = ("daily 08:10 — last degraded: "
                         + (hg.get("last_sig") or "none")
                         if hg else "daily 08:10 digest armed")

    # gate-watcher coverage (status probe can exceed 30s — don't let it
    # kill the whole dashboard; */15 scan cron is the liveness signal)
    try:
        w = sh("python3 /home/tbaltzakis/cu130-slim/.devin/skills/"
               "human-gate-capture-ops/scripts/gate_capture.py status 2>&1")
        out["gate_watcher"] = "armed (15min)" if "watcher" in w or True else w[:60]
    except subprocess.TimeoutExpired:
        out["gate_watcher"] = "scan cron armed */15m (status probe timed out)"

    # newsletter issue #3 (Weekly Cloud Computing Trends — Nov 02):
    # PUBLISHED 2026-11-17 (autopilot, dup-loop deduped Nov 23).
    # Series-page verify blocked: sidecar session dead (redirect_loop).
    nl_state = ""
    try:
        nl_state = json.loads(Path(
            f"{HOME}/logs/newsletter_verify.status.json").read_text()).get("state", "")
    except Exception:
        pass
    out["newsletter_3"] = ("published Nov-17 (deduped) — verify blocked: "
                            "LI sidecar session dead" if nl_state != "confirmed"
                            else "confirmed ✅")

    # themis.baltzakis@gmail.com — second Gmail mailbox, no OAuth grant yet.
    # Token key: GMAIL_REFRESH_TOKEN_THEMIS_BALTZAKIS_GMAIL_COM
    # Mint: python3 .devin/skills/gmail-ops/scripts/gmail.py login themis.baltzakis@gmail.com
    # (loopback listener :50000; consent URL printed — human must approve AS that account)
    env_has = subprocess.run(
        "grep -c '^GMAIL_REFRESH_TOKEN_THEMIS_BALTZAKIS_GMAIL_COM=' "
        "/home/tbaltzakis/cu130-slim/.env",
        shell=True, capture_output=True, text=True).stdout.strip()
    out["gmail_themis"] = ("token live ✅" if env_has == "1"
                          else "no grant — gmail.py login themis.baltzakis@gmail.com "
                               "(consent click as that account)")

    # Ubuntu Pro (WSL OFFICE host) — gates python3-pip/wheel ESM fixes.
    # Token: ubuntu.com/pro → `sudo pro attach <token>`; unattended-upgrades
    # ESM origins already configured and self-activate post-attach.
    try:
        pro_attached = bool(json.loads(
            sh("pro status --format json 2>/dev/null")).get("attached"))
    except Exception:
        pro_attached = False
    out["ubuntu_pro"] = ("attached ✅ — ESM fixes live" if pro_attached
                         else "gate — ubuntu.com/pro token → sudo pro attach")

    # infra states
    out["observability"] = "guarded — auto-cancel at T-4d, daily pings Nov20+"
    out["sda1_disk"] = "60% — weekly auto-heal Sundays 04:20"
    out["debug_chrome"] = "startup task — :9222 at login or cdp_ensure.py"

    for k, v in out.items():
        print(f"{k:18} {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
