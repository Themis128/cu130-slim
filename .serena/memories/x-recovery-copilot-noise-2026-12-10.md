# X recovery + Copilot noise closeout (2026-12-10)

## Copilot quota-fail email noise — BOTH sources killed
- Repo source: `pr-autopilot.yml` Copilot-review step removed in PR #3458 (merged).
- Personal source: `github.com/settings/copilot/code_review` → "Automatic Copilot code review" toggled OFF via CDP on Windows debug Chrome, verified persisting after reload. "Review new pushes" and "Review drafts" already off. New PRs should get ZERO Copilot requests now.
- CDP endpoint for that Chrome: `http://100.83.120.93:9229` (tailnet IP, NOT localhost; profile `C:\Users\tbaltzakis\chrome-debug-profile`, headless). Also :9330 same profile, :9333 idika-watch. Newer Chrome requires **PUT** for `/json/new`.
- The toggle is a Primer `button[class*=ToggleSwitch-SwitchButton]` with `aria-pressed` — plain `.click()` works there (React).

## X account recovery (all done, no human gate)
- Drove the full chain on the bridge `http://127.0.0.1:9223` (`/session/evaluate`, `X-Platform: twitter` header): begin_password_reset → email code (gmail-local MCP) → set NEW password → TOTP → skip passkey → logged in as @TBaltzakis.
- `TWITTER_LOGIN_PASSWORD` rotated via that reset; written through `cred_set.py` (store + root/standalone .env converged). Old password dead.
- Burned backup code `rskv6c97ef4d` REGENERATED on x.com settings → login_verification/backup_code → "Generate a new backup code". Old code dead. New code lives ONLY in secret store `X_BACKUP_CODE` + .env mirrors (never in memory/docs).
- Fresh web cookies harvested via `POST /session/extract` → stored as `X_WEB_AUTH_TOKEN`, `X_WEB_CT0`, `X_WEB_COOKIES_JSON` (dict {auth_token,ct0,twid,guest_id}).
- Second login (after context died) works fully unattended: username → Continue → password → TOTP auto-submits on fill.

## X jf-flow driving gotchas (bridge :9223)
- Plain `.click()` does NOT advance jf onboarding screens — need real pointer sequence: pointerdown/mousedown/pointerup/mouseup/click dispatched on the element.
- Recovery-method screen: click the option (real-click) THEN the `div[role=button].jf-nav` FAB (real-click) to advance. The unlabeled icon button is BACK (opens "Leave log in?" → Cancel).
- The jf flow auto-advances after TOTP fill sometimes without a button click.

## Bridge (:9223) fragility notes
- `POST /session/extract` harvests cookies ONCE, then the playwright context errors/closes ("Target page... closed"); harvest immediately after login.
- During session transitions / contention the whole API can go 000 for ~30-60s — it self-recovers; wait and retry, don't hammer.
- Session is shared across platforms: another consumer switched the page to instagram mid-drive; always re-assert navigation before driving.

## Docker integration flap (2026-12-10)
- Entire WSL↔Docker-Desktop integration dropped (~1 min): all container ports 000, docker.sock dead, `dd-user-distro-proxy.service` flapping activating→active. Self-healed via Restart=always — do NOT `wsl --shutdown` (kills agent session); `wsl_docker_doctor.py fix` L1 is enough, usually just wait.

## PR state
- #3458 merged (autopilot Copilot-step removal), #3457 merged (mem scrub), #3454 merged. Open: #3464 draft (media-qa captioner).
