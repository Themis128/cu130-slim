# gates-ops — the last physical gates, scripted

Every remaining owner action, mapped to a tool. All use either the root CDP
session (`consent-root-ops` — run `start-chrome-debug.bat` once), ADB on the
S22+, or the GitHub pipeline. Never prints secrets.

| Gate | Tool | Human part |
|---|---|---|
| #786 WhatsApp Cloud API terms | `cdp_click.py "https://business.facebook.com/wa/manage/home/" "Accept|Agree"` | debug Chrome open + logged in |
| #785 Meta evidence upload | `cdp_click.py <console-url> "Upload|Continue"` | same |
| X re-auth approve | `cdp_click.py <oauth-url> "Authorize|Approve"` | same |
| #789 TikTok profile link | `tiktok_profile_edit.py probe` → manual row tap | S22+ ADB + one real-finger tap |
| #793/#794/#795 approvals | `gate_check.py` + reply `approve`/`done` on the issue | one word |
| ~~#788 IG password~~ | **DONE 2026-11-30** | owner rotated Meta Account password → all stores updated | n/a — heal lanes unblocked |

## gate_check.py

Lists every open issue with its live-verified unblock action — run anytime:

    python3 .devin/skills/gates-ops/scripts/gate_check.py

## gate_probe.py

Live-state companion to gate_check — probes each gate right now (container
env, `*_tool.py` CLIs inside social-api, `adb devices`, `gh issue list`) and
prints `live:` evidence plus the residual human action. `--json` for
machines. Read-only, never prints secrets:

    python3 .devin/skills/gates-ops/scripts/gate_probe.py

## cdp_click.py <url> <text-regex>

Drives the user's real logged-in Chrome (CDP :9222): navigates, finds a
button/link whose text matches the regex, clicks it, reports what happened.
Needs `websocket-client` on Windows python and the debug Chrome running.

## tiktok_profile_edit.py

ADB (S22+) TikTok profile-edit driver — node-driven (uiautomator dump), not
fixed coordinates. Commands: `probe` (node map of current screen),
`open-edit [handle]` (deep-link → bio tap → ProfileEditActivity, with
force-stop retry when TikTok restores drafts/watch surfaces), `set-website
<url>`.

Verified 2026-11-30 on @cloudless.gr (business profile): the CURRENT edit UI
has NO "Website" field — only photo/header/Name/Username/Bio + an "Others"
section of link rows (TikTok Studio, Business Suite) below the fold. Row
taps and their ⋮ Menu taps are INERT to injected `input tap` (real-finger
taps may still open the sheet). The add-link affordance lives in TikTok
Studio / business.tiktok.com, not this screen — see `tiktok-verification`
for the sidecar DOM path. `set-website` fills the field on older consumer
UI builds and otherwise prints the manual path.

## Consolidated remaining-input map (2026-10-29)

| Gate | State | The one act | Auto-finisher |
|---|---|---|---|
| X OAuth/2FA | armed | Google sign-in in debug window | `gate_runner2.py` x-watch + `totp-ops` |
| #786/#785 Meta | **blocked** | co-admin or new portfolio — Meta's own answer | none — account-level restriction |
| ~~#788 Instagram~~ | **resolved** | Meta Account password rotated + stored 2026-11-30 | `session_bootstrap.py` can run |
| #793–795 | needs word | `approve`/`done` replies | owner-gate 6h pipeline |
| TikTok #789 | rejected ×2 | doc-type fix — see `tiktok-verification` | rerun flow after type fix |

Runner: `gate_runner2.py` = clone→debug→forwarder→watch→click, single call.
