# LinkedIn phone DM lane (linkedin-phone-ops) — 2026-12-10

Fallback lane for LinkedIn personal DMs when ALL browser lanes are dead
(sidecar :9225 RATE_LIMITED/relogin-failed, MCP 429, debug Chrome :9229 down,
phone Chrome LinkedIn logged out). The Galaxy S22+ native app
(com.linkedin.android) holds the live session.

Tool: cu130-slim `.devin/skills/linkedin-phone-ops/scripts/li_phone.py`
(mirrored `.cursor/skills/`). Commands: status/open/search/open-thread/read/send/watch.
Non-ASCII (Greek) sends go through Termux clipboard (ssh -p 8022
u0_a357@100.84.31.85, termux-clipboard-set) + keyevent 279 paste —
`input text` is ASCII-only. Script verifies composer text before Send
because alert daemons can clobber the clipboard mid-send.

Reply watcher LIVE in cron: `17,47 * * * * li_phone.py watch
"Konstantinos Papadellis" "Yannis Vitzilaios" --scroll 6 --tg` — P2
Telegram alert on new inbound via tg_alert.py -> @Cloudless_newbot ->
cloudless-ops channel (token verified live 2026-12-10). Deduped via
~/.local/state/li-reply-watch/state.json. Busy/locked/stolen-focus ->
SKIP with honest reason, never hijacks, never false-OKs.

Merged to master: skill #3432 (33c241dfc), watch guards #3438
(475ce142b, rebuilt from #3436), plus a parallel-agent CDP variant
#3439 (e363624d2) extending the lane.

First used 2026-12-10 to send OTE Cybersecurity Architect application
updates: Vitzilaios (English, active mentorship thread) and Papadellis
(Greek, thread cold since Oct 2022). Full playbook + node IDs +
gotchas in the SKILL.md — do not duplicate here.