---
name: linkedin-article-ops
description: Post a long-form LinkedIn article or newsletter issue through the SocialAuto pipeline — package format, enqueue/dispatch commands, sidecar flow semantics (flow mutex 409s, shared-tab hijack history), and the failure-mode quick table. Use when publishing an article/newsletter, checking "did it post", or debugging a failed newsletter_issues row.
---

# linkedin-article-ops

LinkedIn has **no article/newsletter API** — the browser sidecar is the
only publish path, and every post must still go through the SocialAuto
newsletter queue (dedup, quality gate, audit trail). This skill is the
operational runbook; `linkedin-newsletter-ops` owns subscriber sync and
the deeper pipeline docs.

## Canonical path

```
package dir → newsletter_pipeline.py enqueue → DB row (slug dedup)
  → newsletter-issue-dispatch beat (~5 min) → sidecar /newsletter/publish
  → article_url on the row
```

Package layout (see `pipeline-assets/newsletter-neuralese/` for a
reference): `newsletter.html` (article body, numbered citations),
`post_description.txt` (companion feed post + hashtags),
`newsletter-meta.json` (`slug`, `title`, `category`), infographics.

```bash
# audit + upload media + enqueue (idempotent on slug)
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py \
  enqueue --package pipeline-assets/newsletter-<slug> --hold-hours 2

# dispatch + watch
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_pipeline.py \
  dispatch --issue ISSUE_ID --watch-minutes 25

# failed/stuck issue one-shot recovery (classify → heal → requeue → watch)
python3 .devin/skills/linkedin-newsletter-ops/scripts/newsletter_recover.py SLUG --watch 900

# did it actually post? DB row + live URL check
python3 .devin/skills/linkedin-article-ops/scripts/article_verify.py SLUG_OR_UUID
```

## Sidecar flow semantics (learned 2026-12-10, PR #3515)

The sidecar drives **one shared tab**. A flow mutex now protects it:

- `withFlow` wraps every page-driving route (`/newsletter/publish`,
  `/post/*`, `/messages/*/send`, `/connect`, company posts).
- While a flow runs, ALL other endpoints that could navigate/mutate
  return `409 {"busy":true}` — except read-only probes: `/health`,
  `GET /session` (degrades to a cookie check), `/screenshot`,
  `/debug/{eval,page-text,buttons,all-cookies,wait,form-html}`.
- **A 409 during a publish window is expected backpressure**, not an
  outage — lanes retry next cycle. Do not "fix" it by restarting the
  sidecar mid-flow.
- `flowInFlight` clears in `finally` — a crashed flow cannot wedge the
  mutex (process restart also resets it).

Publish-step surface: the editor's **Next** button opens an in-place
"Create post modal" (`[role=dialog]`, Quill `.ql-editor` for the
companion description, `.share-actions__primary-action` = Publish,
`share-actions__scheduled-post-btn` = Schedule). It does NOT always
navigate — the handler races nav-vs-modal. Companion description and
schedule fields live inside that modal.

## Failure-mode quick table

| Symptom in `last_error` | Cause | Fix |
|---|---|---|
| `image/video insert button not found`, `Next/publish button` missing, URL = `/in/<someone>/recent-activity/all/` or `/feed/` or `/messaging/` | **Shared-tab hijack** — another lane navigated mid-flow (pre-mutex runs) | Already fixed by flow mutex; if it recurs on an old container, hot-copy `server.js` + restart |
| `Could not find the final Publish/Schedule button` | Share modal rendered late or selectors drifted | Patched selectors in tree; check `article-publish-dead-*` screenshot in `/data/tmp/` |
| `article editor did not render within 240s` | Cold mount / throttle wall (`navigation_http_error`) | Warm `/feed/` first; respect circuit cooldowns — every probe extends them |
| `circuit open until <ts>` | LinkedIn throttle (429/403 shells) | Wait it out; `newsletter_recover.py --clear-circuit` only when reason is stale |
| `session dead` / `device_approval` | Cookies lost or 2FA push pending | `newsletter_recover.py --relogin`; approve on phone |
| Issue stuck `publishing` forever | Dispatch task killed by worker restart; Redis lock `newsletter:issue-dispatch:lock` stale (TTL ~40min) | `DEL` the lock key + reset row to `queued, attempts=1, scheduled_for=now()` |
| Sidecar `page_ok:false` / `browser_connected:false` after restart | Browser still cold-starting through the socks proxy | Wait 60–90s; check `/health` again before acting |

## Ops notes

- **Canonical sidecar**: `dev-linkedin-browser-sidecar` (compose project
  `cu130-slim`). Standalone `linkedin-browser-sidecar` is retired —
  leave it stopped. Egress = phone microsocks
  `socks5://100.84.31.85:18080` (mobile-IP trust); if the phone dozes,
  port 18080 refuses — wake Termux or accept warp-proxy fallback
  (`socks5://warp-proxy:1080`, proven 2026-12-09).
- **Hot-patch drift**: `server.js` is baked into the image; fixes are
  `docker cp`'d into the running container. After any recreate, verify
  `docker exec dev-linkedin-browser-sidecar grep -c flowInFlight
  /app/server.js` ≥ 2 or re-apply.
- **Never publish outside the queue** — no direct platform calls; the
  `posts`/`newsletter_issues` row + media library + dedup guard are the
  audit trail. `findPublishedArticleByTitle` protects against
  double-publish when a retry overlaps a manual finish.
- **Verify before declaring victory**: `article_verify.py` checks both
  the DB row and a live HTTP 200 on `article_url` — a `published` row
  with a dead URL means the verifier lagged, not that it shipped.
