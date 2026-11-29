# LinkedIn org-page engagement (cloudless.gr Company Page)

Engage LinkedIn **as the cloudless.gr Company Page** (`urn:li:organization:108614163`)
through the Community Management REST API — app `264925843` (Standard Tier),
`w_organization_social_feed` scope. **No browser, no sidecar** — fully
independent of the LinkedIn web-session restriction/circuit state.

Tool: `social-automation/backend/scripts/li_org_engage.py` — runs inside
`social-worker-default` (script lands at `/app/scripts/` on image rebuild).
Same dedup ledger, caps, and warmup gate as the `engage_linkedin_watchlist`
worker — manual passes stay honest, never double-engage.

## Commands

```bash
# inside social-worker-default
python /app/scripts/li_org_engage.py status      # actors, watchlist, today's counts vs caps, warmup
python /app/scripts/li_org_engage.py posts       # recent watchlist posts w/ age + acted markers
python /app/scripts/li_org_engage.py engage --actor org --max 3
python /app/scripts/li_org_engage.py engage --actor member --reaction APPRECIATION --dry
python /app/scripts/li_org_engage.py react urn:li:share:… --actor org
python /app/scripts/li_org_engage.py comment urn:li:share:… "text" --actor member
```

## Safety contract (mirrors the worker)

- **Caps/day**: `LINKEDIN_ENGAGE_MAX_REACTIONS_DAY`=10 (member),
  `LINKEDIN_ENGAGE_ORG_MAX_REACTIONS_DAY`=3 (org),
  `LINKEDIN_ENGAGE_MAX_COMMENTS_DAY`=3, posts older than 72h skipped.
- **Dedup journal**: every act → `analytics_events` (`linkedin_engagement`,
  `platform_event_id`=post URN). 409 responses also journal — "already
  reacted" posts stop rescanning.
- **Warmup gate**: while the sidecar circuit is armed
  (`/health.rate_limit_until` set), `engage` refuses writes —
  slide-then-spike resumptions get accounts flagged. `--force` overrides;
  only use for deliberate lane tests.
- **`LINKEDIN_FEED_WRITES=1`** must be set (it is) — service-level write gate.
- **Org page reacts only, never comments** — a brand commenting on
  everything reads as bot behavior (worker rule; keep it in manual passes).

## Error semantics (verified 2026-11-29)

| Signal | Meaning |
|---|---|
| `react` → `201` | reaction placed |
| `react` → `409` | actor already reacted — not a failure; journal + move on |
| `has_reaction` → `403` | probe denied for org actor → returns `None` (unknown) — rely on the journal + 409s, not this check |
| `422` `type groupPost` | group-discussion post — REST-incapable, sidecar/voyager lane only. Only `share`/`ugcPost`/non-group `activity` URNs are actable |

## Watchlist

`LINKEDIN_ENGAGE_AUTHORS` (comma-separated author URNs, `.env` + `deploy/.env`)
— resolved via `list_posts` vanity lookups, currently:

Cloudflare `407222`, Docker `1301808`, GitHub `1418841`, Databricks `3477522`,
OpenAI `11130470`, Anthropic `7936402`, Vercel `16181286`, Supabase `31546644`.
The tool falls back to this built-in set when env is empty. Reads work on
**any** org URN — `r_organization_social_feed` covers non-administered orgs.

## Running a script in the worker before image rebuild

`docker cp` and `docker exec -i` stdin are broken on this host
(fsbridge/proxy class). The worker bind-mounts
`~/cu130-slim/notebooks → /notebooks`:

```bash
cp social-automation/backend/scripts/li_org_engage.py notebooks/
docker exec social-worker-default python /notebooks/li_org_engage.py status
```

Remove the notebooks copy afterward — it's a scratch lane, not a mount you
want scripts living in.

## Anti-ban posture (owner directive 2026-11-29)

- **Never probe the sidecar's LinkedIn session while the circuit is
  armed** — `/session`, `/debug/navigate`, `/debug/eval` all attempt nav;
  each redirect-loop failure re-arms with a longer backoff. Check
  `:9225/health` first; if `rate_limited`, don't touch it.
- `celery-engagement-ingest-li-feed` was gated off via
  `ops_ctl watchers toggle … off` while the restriction persists —
  **re-enable it** (`… on`) once the circuit clears and stays clear, or the
  feed ingest starves.
- API lanes (this tool, watchlist, publish, analytics) never touch the
  restricted session — they are the correct surface during a web block.
