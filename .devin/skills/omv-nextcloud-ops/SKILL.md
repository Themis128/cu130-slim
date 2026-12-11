---
name: omv-nextcloud-ops
description: >-
  Operate the self-hosted Nextcloud workspace on omv (Nextcloud 34, Collabora, Talk HPB, notify-push, cron, redis, postgres, Cloudflare Tunnel) plus the SocialAuto↔Nextcloud integration paths. Use for cloud/office/signal.cloudless.gr, Talk calls, or workspace compose.
---

# Omv Nextcloud Ops

Consolidated skill — each section below was a standalone skill. Member scripts/templates live under `<source-skill>/` inside this directory.

| Section | Source |
|---|---|
| omv Nextcloud workspace ops | `omv-nextcloud-ops` |
| nextcloud-integration | `omv-nextcloud-ops` → `nextcloud-integration/` |

## omv Nextcloud workspace ops

### Node and stack

- **omv node**: `192.168.1.200` LAN / **`github-omv` `100.74.191.58` Tailscale (PRIMARY)**, aarch64, 8 GB RAM, OpenMediaVault + k3s.
  SSH: `ssh -i ~/.ssh/id_rsa_win tbaltzakis@100.74.191.58` via tailnet
  (LAN IP is the fallback); sudo is passwordless (`sudo -n`). Do **not** confuse with
  omv-ha (`192.168.1.130`, 1 GB Pi — mail only, never move workloads there).
- **Live compose project** (OMV plugin-managed):
  `/srv/dev-disk-by-uuid-fa6231ab-eae7-40ea-a4b6-400f767a89d7/compose-files/workspace/`
  with `workspace.yml` (generated), `compose.yml`, `compose.override.yml`.
  Changes go into `workspace.yml` directly or `compose.override.yml`
  (override survives plugin regeneration); a GUI save can regenerate
  `workspace.yml`. Repo copy: `deploy/omv-workspace/docker-compose.yml` —
  keep it in sync via PR. Canonical Nextcloud source since 2026-11:
  `Themis128/cloudless-nextcloud` (this repo's copy is the deploy mirror).
- **Containers**: `nextcloud` (:11000→80), `nextcloud-db`, `nextcloud-redis`,
  `nextcloud-cron`, `collabora` (:9980), `nextcloud-talk-hpb` (TCP+UDP 3478,
  signaling on host port 8090), `nextcloud-talk-recording`, `nextcloud-appapi-harp`,
  `nextcloud-notify-push` (:7867).
- Admin credentials for all services follow the standing convention
  (see global rules — never print them).

### Public access (CGNAT-safe)

- **Cloudflare Tunnel** is the only public ingress — WAN is CGNAT
  (`100.64.0.0/10`), so router port-forwards cannot work.
- Dedicated tunnel **`omv-cloudless`** (`a474360d`) — the `cloudflared-omv`
  docker service on omv (compose + token in `~/cloudflared/`, repo mirror
  `deploy/omv-workspace/cloudflared/`). Config is **remotely managed** on the
  Cloudflare side. It was split off `social-cloudless` (2026-10-05): remote
  tunnels share ONE ingress across all replicas, so an omv replica of the
  social tunnel served social.cloudless.gr/api as 502 (`social-api` doesn't
  resolve there). Never join a replica to either tunnel that can't resolve
  every origin in that ingress.
- Routes: `cloud.cloudless.gr` → Nextcloud, `office.cloudless.gr` → Collabora,
  `signal.cloudless.gr` → Talk HPB signaling, `push.cloudless.gr` → notify-push.

### Storage layout (verified 2026-10)

- **1 TB SSD** (`/srv/dev-disk-by-uuid-fa6231ab-…`, sdb1): all irreplaceable
  state — `workspace/nextcloud-data`, `nextcloud-db`, `nextcloud-html`,
  `appapi-certs`, `Backups/daily-snapshot/workspace`.
- **120 GB drive** (sda1): Docker named volumes for `nextcloud-redis` and
  `talk-recording` scratch `/tmp` — rebuildable, deliberately not migrated.
- Root/eMMC (`mmcblk0p2`, 59 GB): OS only.

### Health-check commands

```bash
ssh -i ~/.ssh/id_rsa_win tbaltzakis@100.74.191.58 \
  "docker ps --format '{{.Names}} {{.Status}}' | grep nextcloud"
## occ inside the container:
docker exec -u www-data nextcloud php occ status
docker exec -u www-data nextcloud php occ background:job list --limit 5 \
  | python3 -c "import sys,json; [print(j['last_run']) for j in map(json.loads,sys.stdin)]"
## cron really running = fresh last_run timestamps (minutes, not hours)
## backups — two tiers (verified 2026-10-20):
# 1) daily same-disk snapshot via /usr/local/sbin/nas-backup (cron.daily):
ls -la /srv/dev-disk-by-uuid-fa6231ab-*/Backups/daily-snapshot/workspace
#    covers nextcloud-db.sql.gz + nextcloud-data + compose-files + RECOVERY_SECRETS.txt
#    fresh check: nextcloud-db.sql.gz mtime should be <26h
# 2) weekly OFF-DISK copy via /usr/local/sbin/nextcloud-backup.sh (cron.d Sun 04:30,
#    added 2026-10-20 — protects against the 916G data disk dying, which tier 1 can't):
#    maintenance:mode on -> pg_dumpall -> rsync nextcloud-data + config/themes ->
#    /srv/dev-disk-by-uuid-a9a5a108-*/NAS-Backup/nextcloud/<stamp> (keep 4)
sudo ls -lt /srv/dev-disk-by-uuid-a9a5a108-*/NAS-Backup/nextcloud/
tail -5 /var/log/nextcloud-backup.log
## external:
curl -sI https://cloud.cloudless.gr/status.php        # expect 200
curl -sI https://cloud.cloudless.gr/remote.php/dav    # expect 401 challenge
```

### Talk connectivity (verified 2026-10)

Three separate pieces — do not conflate:

| Piece | Endpoint | Check |
|---|---|---|
| **Signaling (HPB)** | `signal.cloudless.gr` | `curl https://signal.cloudless.gr/api/v1/welcome` → 200 `{"nextcloud-spreed-signaling":"Welcome",…}`. Root `/` 404 is **normal** (Go service). |
| **STUN** | `stun.nextcloud.com:443`, `stun.cloudflare.com:3478` | UDP binding probe — `scripts/talk-check.py` does this. |
| **TURN** | `192.168.1.200:3478` (eturnal, LAN only) | Answers STUN probes on LAN; **unreachable externally** — CGNAT blocks inbound. |

- **CGNAT reality**: router port-forward exists but WAN `100.80.x.x` is carrier
  NAT. Only fixes: ISP-provided public IPv4 (ask — usually free in GR), or a
  publicly reachable TURN relay.
- **Free hosted TURN status (2026-10-02)**: Metered's Open Relay
  `staticauth.openrelay.metered.ca` is **dead** (all TCP/UDP ports time out;
  the project moved to dashboard-issued rotating credentials that Nextcloud's
  static-secret `occ talk:turn:add` config cannot express). Do not re-add it.
- **Impact without external TURN**: Talk works for most NAT types via STUN
  (direct P2P) and all LAN/WiFi calls via local TURN; only participants behind
  symmetric/restrictive NATs fail. Per official docs, TURN is the last-resort
  relay for those cases.
- TURN on port 443 is the official recommendation for restrictive client
  firewalls — but requires a public IP we don't have under CGNAT.

`occ` config checks:

```bash
docker exec -u www-data nextcloud php occ talk:stun:list
docker exec -u www-data nextcloud php occ talk:turn:list
docker exec -u www-data nextcloud php occ talk:signaling:list
```

`scripts/talk-check.py` runs the external probes (signaling welcome + real
STUN binding requests) and prints an honest pass/fail summary.

### Known quirks

- **Core upgrades wipe 3 custom patches — always re-apply** (verified
  2026-12-11, NC 35.0.2→35.0.4): the entrypoint rsync overwrites
  `lib/private/User/Session.php` (retry-once password check),
  `.htaccess` (agent-ready block, PREPENDED lines 1..`# --- /agent-ready ---`)
  and `robots.txt` (AI-crawler directives appended). Snapshots +
  idempotent re-apply script live in
  `compose-files/workspace/patches/` (`reapply-patches.sh` — run as root
  after every core bump; the `.well-known` agent FILES survive). Compose
  file of record is **compose.yml** (workspace.yml is stale
  plugin-generated — containers' `config_files` label confirms).
- **Off-host data backup = restic→R2** (added 2026-12-11):
  `/usr/local/sbin/restic-nextcloud-backup.sh`, cron.d nightly 02:30,
  backs up nextcloud-data (46G) + camera-recordings (72G) + nightly DB
  dumps to the same R2 repo as config backups. omv-ha is NOT a backup
  target (12GB free). `/Camera recordings` mount is read_only.
  trusted_proxies = 172.18.0.0/16 + 192.168.1.0/24 (edit config.php
  directly — `occ config:system:set trusted_proxies <idx>` silently
  no-ops on this array). Postgres shared_buffers=768MB (RAM-tight host).
- **OpenMetrics `/metrics` endpoint** (NC 33+, live 2026-10-15): Prometheus
  on the omv k3s cluster scrapes `http://192.168.1.200:11000/metrics` via
  ScrapeConfig `monitoring/nextcloud-metrics` (manifest in cloudless.gr
  `infrastructure/monitoring/blackbox-exporter.yaml`, dashboard
  `nextcloud-omv`). Endpoint is IP-allowlisted —
  `openmetrics_allowed_clients` in config.php must contain the **docker
  bridge CIDR `172.18.0.0/16`**, not just the pod/LAN CIDRs: pod→published-
  port traffic arrives at Apache NAT'd as `172.18.0.1` (docker bridge
  gateway), so a `10.42.0.0/16`-only allowlist 403s every scrape. Symptom:
  target `down` with `server returned HTTP status 403` while LAN curl
  succeeds. Set array values per-index:
  `occ config:system:set openmetrics_allowed_clients <idx> --value=<CIDR>`.
- **Apache segfault crash-loop** (hit 2026-10-07→15, fixed by restart):
  signature = `cloud.cloudless.gr` 502 through the tunnel + container
  `unhealthy` + log full of `child pid <n> exit signal Segmentation
  fault (11)` every few seconds while `nextcloud-cron`/background jobs
  keep working (PHP itself is fine — only web workers die). Cause is
  volatile state (APCu/php-redis SHM corruption), not code — the image
  hadn't changed. Fix: `docker restart nextcloud` (~40s blip), verify
  `status.php` 200 + zero new segfaults. **Then backfill**: media uploads
  during the outage silently skipped their mirror —
  `SELECT id FROM media_assets WHERE meta_data->>'nextcloud_path' IS NULL
  AND created_at > now() - interval '<N> days'` and enqueue
  `export_media_to_nextcloud.delay(str(id))` per row from inside
  `social-worker-media` (the skill scripts' manual-export one-liner works
  too, one call per asset).
- **Fontconfig tmpfs** (PR #244, live on omv): `/var/cache/fontconfig` was
  root-owned → `www-data` warnings + per-request font rescans. `tmpfs` mounts
  on `nextcloud`, `nextcloud-cron`, `notify-push` fix it. If the warning
  reappears after a `workspace.yml` regeneration, re-apply.
- `.well-known/caldav` 301s to `http://` (Apache `.htaccess` static redirect
  ignores `overwriteprotocol`) — cosmetic, Cloudflare upgrades to HTTPS.
- **System-dir tmpfs masks** (PR #271/#273, live on omv): six dirs under
  `/omv-storage` (`omv-ai-cluster`, `k3s-data`, `workspace`,
  `compose-files`, `tempo-data`, `lost+found`) are masked by empty tmpfs
  overlays so DAV never lists/writes them and containerd symlink trees
  stop logging `Following symlinks is not allowed`. `lost+found` uses a
  long-syntax `type: tmpfs` volume with `mode: 0o755` — plain `tmpfs:`
  entries inherit the underlying dir's `2770 root:root` and resurface a
  scan `Permission denied`. Regeneration drops them; re-apply.
- **Stale filecache purge**: when masking/hiding dirs that were already
  indexed, `occ files:scan` can fail to remove stale rows — the scanner's
  bulk delete hits PostgreSQL's 65535-parameter cap and rolls back
  (`Removed: 0`, log shows `number of parameters must not exceed 65535`).
  Fallback that worked: chunked SQL
  `DELETE FROM oc_filecache WHERE fileid IN (SELECT fileid FROM
  oc_filecache WHERE storage=<ext-storage id> AND path LIKE '<dir>/%'
  LIMIT 30000)` looped to zero (deleted ~364k rows). Find the storage id
  via `oc_storages` (`local::/omv-storage/` = 5); filecache paths are
  storage-relative, no `files/` prefix.
- **WAN blip → tunnel 502s** (signature first seen 2026-11-06, recurring
  ~daily): `cloud/cloudless.gr` (and office/signal/push) return Cloudflare
  502/530 for ~1–8 min while `cloudflared-omv` logs show all 4 QUIC conns
  dying simultaneously with `timeout: no recent network activity`, then
  re-registering on their own. Cause is the CGNAT ISP uplink dropping,
  not Apache and not cloudflared — eth0 never flaps, tailscaled also
  logs failures in the same window. Two events hit ~03:00 UTC on
  consecutive nights (likely ISP maintenance/session resets). Nothing
  local prevents it; two mitigations shipped 2026-11-08:
  - cloudflared metrics now exposed on `127.0.0.1:60123` (`--metrics`
    in `~/cloudflared/docker-compose.yml`) — `GET /ready` = 200 while
    any edge conn is registered. Quick check: `curl -sf 127.0.0.1:60123/ready`.
  - **`cloudflared-tunnel-watchdog`** (systemd timer, every 2 min,
    `/usr/local/sbin/cloudflared_tunnel_watchdog.py`): after 3
    consecutive `/ready` failures (~6 min of zero registered conns) it
    `docker restart`s the container — covers wedged cloudflared cases
    the built-in retry loop doesn't; 30-min cooldown, ntfy notice via
    the wedge-watchdog env file. Repo mirror: `host-scripts/`.
  - **`sip-bridge-watchdog`** (systemd timer, every 2 min,
    `/usr/local/sbin/sip_bridge_watchdog.py`): watches the
    `talk-sip-bridge` linphone dial-in container via its control API
    (`127.0.0.1:8765/status`). Heal ladder: unregistered → POST
    `/toggle` off+on (forces a real REGISTER; 5-min toggle cooldown) →
    after ~6 min still unregistered → `docker restart` (30-min
    cooldown, **deferred while `active_call` is set** so live callers
    aren't dropped). Container down → `docker compose up -d` on the
    bridge compose (`/srv/dev-disk-by-uuid-…/talk-sip-bridge/compose.yml`).
    The compose service also carries a `healthcheck` (same
    `/status`→`registered` probe, 90 s start_period) so
    `nas-auto-remediate --docker-health` restarts a persistently
    unhealthy bridge as a third tier. ntfy via the shared
    wedge-watchdog env file. Repo mirror: `host-scripts/`.
  - **talk-sip-bridge failure signature** (2026-11-29): `registered:false`
    with ZERO REGISTER attempts in logs = dead UDP binding (Starlink
    CGNAT churn), not a flap — the watchdog ladder eventually covers it
    but the fast heal is a manual `POST /toggle` via the control API on
    omv (`curl -X POST 127.0.0.1:8765/toggle`) → forces a real REGISTER →
    `registered:true` in seconds. Verified live 2026-11-29.
  - **Talk SIP dial-in** (linphone `cloudlessgr`, container
  `talk-sip-bridge`, `/srv/dev-disk-by-uuid-…/talk-sip-bridge/`):
  caller dials `sip:cloudlessgr@sip.linphone.org` → bridge answers
  (`BRIDGE_CONFERENCE_NUMBERS=cloudlessgr`) → spoken IVR
  (piper-synthesized WAVs in `./prompts`, mounted `/app/prompts`,
  `BRIDGE_IVR_PROMPT_WAV` en+el comma-separated) → caller keys a
  numeric meeting id → joined to that SIP-enabled room. **Caller who
  keys nothing drops into `BRIDGE_DEFAULT_ROOM`** (= consult room
  `3294636523`) via a local patch to `dialin_ivr.py`
  (`fallback_token` param; re-apply with
  `host-scripts/patch_ivr_fallback.py` if the bridge source is ever
  re-cloned). Room tokens must be all-digits for DTMF — create
  SIP-enabled rooms with `sipEnabled:2` at OCS create time so Talk
  issues a numeric token. Local patches vs upstream: SHA-256 digest
  auth in `sip_messages/sip_requests/sip_registrar/sip_call` +
  IVR `fallback_token` — both only on omv host source, not upstream.
- Only real fixes for WAN loss itself: dual-WAN/4G failover on the
    router, or an ISP ticket for the recurring CGNAT drops.
- Recreated containers = ~40 s Nextcloud blip; fine for ops work.

## nextcloud-integration

Integrate the omv Nextcloud workspace (`cloud.cloudless.gr`, NC 34) with
SocialAuto, n8n workflows, and cloudless.gr. Covers WebDAV ops, OCS public
shares, the n8n nextCloud node pitfalls, drop-folder automation, and the
canonical credential layout.

For stack ops (containers, Talk, tunnels, storage) see `omv-nextcloud-ops`.

### Credentials — app password only

- Authenticate with a **Nextcloud app password**, never the account login
  password. Create: `docker exec -u www-data nextcloud php occ user:add-app-password '<uid>'`
  (on omv via SSH). It prints the token once — store it, don't echo it.
- Env vars consumed by `scripts/nextcloud-dav.py` and the SocialAuto backend:
  ```
  NEXTCLOUD_EXPORT_ENABLED=true
  NEXTCLOUD_DAV_URL=https://cloud.cloudless.gr/remote.php/dav/files/<uid>
  NEXTCLOUD_USERNAME=<uid>
  NEXTCLOUD_APP_PASSWORD=<app-password>
  NEXTCLOUD_EXPORT_ROOT=SocialAuto
  ```
  Live values live in the repo-root `.env` (gitignored); `.env.example`
  documents the shape. `nextcloud-dav.py` falls back to reading `.env`.

### Folder layout (workspace convention)

```
SocialAuto/            media mirror root (NEXTCLOUD_EXPORT_ROOT)
  media/               auto-exported assets, mirrors storage_path Y/m/d folders
                       (media_storage.py strftime("%Y/%m/%d") — e.g. media/2026/10/05/…)
  _inbox/              DROP FOLDER → n8n drafts a post per file
    processed/         handled files land here (timestamped)
    failed/            error-branch quarantine — files that failed any pipeline
                       step (download/upload/copy/draft) MOVE here so the
                       15-min schedule doesn't retry them forever. The scan
                       skips `/processed/` and `/failed/` paths.
Marketing/checklist/   monthly automation-checklist.pdf versions
Client-Portals/        per-client share folders (see client-portal flow)
```

### `scripts/nextcloud-dav.py` — the DAV tool

```bash
python3 .devin/skills/omv-nextcloud-ops/nextcloud-integration/scripts/nextcloud-dav.py \
  list SocialAuto/media | upload ./a.png SocialAuto/media/a.png | \
  move a b | mkdir dir | delete path | download r l | share path [--label L] [--expire YYYY-MM-DD] [--password P]
```

- `share` prints the public URL (`https://cloud.cloudless.gr/index.php/s/<token>`).
  Always sends explicit `permissions=1` (read-only): Nextcloud has a bug where
  omitted permissions apply a wrong mask (GH nextcloud/server#37774).

### `scripts/nc_sync_audit.py` — phone-sync hygiene tripwire

Weekly cron (`23 6 * * 1`, `--alert` → TG #ops) audits the Android
folder-sync/instant-upload surface after the 2026-11-11 dedupe incident:

- `InstantUpload/` children vs expected set — flags the `null/` album-path
  bug signature and any unexpected folder
- filename overlap across `InstantUpload/Camera`, `InstantUpload/null/DCIM/Camera`,
  `PhoneBackup/DCIM/Camera` — catches duplicate upload paths re-appearing
- recursive `conflicted copy` scan under `InstantUpload` + `PhoneBackup`
- omv trashbin retention sanity via SSH (`~/.ssh/omv_id_rsa` →
  `tbaltzakis@192.168.1.200` → `docker exec nextcloud php occ …`)

Exit 0 = clean, 1 = findings (alerted), 2 = config error. Read-only; safe
for cron. Companion fixer: `scripts/nc_dedupe.py` — checksum-verified
(`oc:checksums` SHA1) duplicate cleaner; DELETEs byte-identical files in
dup dirs, MOVEs mismatches to `Conflicts-Archive/Dedupe-<date>/` (reversible).
Canonical phone config: ONE auto-upload `DCIM/Camera →
/InstantUpload/Camera` + `DCIM/Screenshots → /InstantUpload/Screenshots`;
Windows desktop client excludes `PhoneBackup` via `sync-exclude.lst`.

### WebDAV notes that bit us (verified 2026-10)

- **Two DAV roots exist**: `/remote.php/dav/` (current) and
  `/remote.php/webdav/` (legacy alias — both live, 207 on PROPFIND).
  Per-user files root for API calls: `/remote.php/dav/files/<uid>/`.
- PROPFIND `d:href` values are absolute paths — strip the
  `/remote.php/dav/files/<uid>` prefix yourself; collections end with `/`.
- `MOVE` needs a **full URL** `Destination` header.
- `MKCOL` is idempotent: 201 created, 405 already exists.
- OCS Share API: `POST <base>/ocs/v2.php/apps/files_sharing/api/v1/shares`
  with `OCS-APIRequest: true`, `shareType=3` = public link, `shareType=10` =
  Talk conversation share.

### n8n integration — DO NOT use the nextCloud node for path-sensitive ops

- **n8n issue #8802 (open)**: the `nextCloud` node's folder-list does
  `d:href.slice(19)`, hardcoded for `/remote.php/webdav/` prefixes. With the
  modern `/remote.php/dav/files/<uid>` credential URL it returns mangled
  `es/<uid>/...` paths → downstream download/move fails "could not be found".
- **Pattern that works** (see `n8n-workflows/nextcloud-drop-to-draft.json`):
  plain `httpRequest` nodes — `PROPFIND` + `Depth: 1` to list, `GET` for
  download (`options.response.responseFormat: "file"` → binary `data`),
  `MOVE` + full-URL `Destination` header. Auth = **`httpBasicAuth` credential**
  (`type: "httpBasicAuth"`, fields `user`/`password` — NOT the `nextCloudApi`
  type which wants `webDavUrl`).
- **Workflow JSON required fields for import** (learned the hard way):
  top-level `id` (string slug — import fails "null id" without it), `name`,
  `nodes`, `connections`, `settings`; and **`webhookId` on every webhook
  node** — the UI assigns it, imports must carry it explicitly or the
  production webhook never registers (n8n 2.x: `active:true` +
  `activeVersionId` alone is not enough).
- Deploy: `n8n_deploy_workflow` MCP (imports + publishes) →
  `n8n_activate_workflow` → **restart n8n container** — triggers/webhooks
  register only at activation/startup.
- Login nodes need the `Generate TOTP` code node (`SOCIAL_TOTP_SECRET`) feeding
  `otp` on the form body — copy verbatim from `twitter-text-post.json`.

## nextcloud MCP server (agent access)

- **`nextcloud` MCP is registered in `.devin/mcp_config.json`** →
  `http://127.0.0.1:9231/mcp`. Backed by the `nextcloud-mcp-server` compose
  service (`ghcr.io/cbcoutinho/nextcloud-mcp-server`, pinned tag — bump
  deliberately) running in cu130-slim, streamable-http on host `:9231`.
- **110+ tools** across the workspace: Notes, Calendar/Todos, Contacts,
  Files/WebDAV, Deck, Cookbook, Tables, Sharing, News, Mail, Collectives,
  Talk, Shopping List. Use for anything a human would do in the NC UI —
  file ops beyond `nextcloud-dav.py`, calendar lookups, Deck cards.
- **Auth**: single-user BasicAuth mode — the container holds
  `NEXTCLOUD_USERNAME` + `NEXTCLOUD_APP_PASSWORD` (same app password as the
  media-export mirror). MCP clients need no credentials; the endpoint is
  bound to `127.0.0.1` only — do NOT expose the port.
- Semantic search/vector sync is **off** (`VECTOR_SYNC_ENABLED` unset);
  OCR, Qdrant and webhook sync can be enabled later via compose envs.
- Health: `curl -sf http://127.0.0.1:9231/health/live`; management
  `/api/v1/status` reports version + auth_mode.

### SocialAuto backend integration (shipped)

- `app/services/nextcloud_export.py` — mirrors every `media_assets` row to
  `<root>/media/<storage_path>` via WebDAV MKCOL+PUT; records
  `meta_data.nextcloud_path`; `create_public_share()` wraps the OCS call.
- `app/worker/tasks/nextcloud.py::export_media_to_nextcloud` — media queue,
  enqueued from `media_storage.py` alongside auto-tag when
  `NEXTCLOUD_EXPORT_ENABLED=true`. Never raises into the request path.
- Manual export of an existing asset:
  `docker exec social-worker-media celery -A app.worker.celery_app call app.worker.tasks.nextcloud.export_media_to_nextcloud --args='["<asset_uuid>"]'`
- `app/services/nextcloud_sync.py` + beat task `sync-nextcloud-surfaces`
  (every 3h at :25) — data-driven ops surfaces fed from real Postgres rows:
  - **Tables** `NEXTCLOUD_TABLE_ID` ("SocialAuto Metrics", id 2): one row per
    account/day — Date `datetime:date`, Platform `selection` (option **id**,
    not label), Metric `text:line`, Value `number`, Delta `number`,
    Notes `text:line`. Row `data` must be an object keyed by column id —
    the `{columnId,value}` list form 500s with "column id 0". Same-day
    value changes PUT-update the existing row.
  - **Deck** `NEXTCLOUD_DECK_BOARD_ID` ("SocialAuto Content Pipeline",
    id 2): cards carry a `post:<uuid>` marker line in the description;
    status→stack map draft→Drafting, review→In Review, approved/publishing/
    scheduled→Scheduled, published→Published, failed→Needs Attention.
    Moves go through `PUT …/reorder` (body `stackId` = destination) and are
    re-verified — buggy Deck builds recreate instead, carrying labels,
    assignees, duedate, and only deleting the source after the copy exists.
    Cards whose post falls out of scope get `PUT …/archive`, not delete.
  - `NEXTCLOUD_SYNC_TEAM_ID` scopes the export to one team; empty = all
    teams (fine for the single-team admin install).

### Drop-folder → draft workflow (n8n `nextcloud-drop-to-draft`)

- Every 15 min (schedule) or `POST /webhook/nextcloud-drop-to-draft` (manual):
  PROPFIND `SocialAuto/_inbox` → per file: download → `/api/v1/media/upload`
  → `/api/v1/ai/generate-content` → `POST /api/v1/content/posts` (**draft,
  never publish**) → MOVE to `_inbox/processed/<ts>-<name>`.
- Any pipeline failure (download/upload/copy/draft) routes via
  `continueErrorOutput` → MOVE to `_inbox/failed/<ts>-<name>`; the run returns
  `{status:"failed", file, error}` instead of leaving the file for infinite
  15-min retries. `Generate Copy` is pinned to `provider:"cloudflare"` while
  DMR is being reworked — revert to auto-routing once DMR is stable.
- Webhook body overrides: `{"platform": "...", "account_id": "...", "tone": "...", "prompt": "..."}`
  (defaults: linkedin, Cloudless company page).
- Deployed workflow id: `nextcloud-drop-to-draft`; n8n credential:
  `Nextcloud WebDAV basic` (httpBasicAuth).

### Client portals + Talk calls

- Per-client: `nextcloud-dav.py mkdir 'Client-Portals/<client>'` →
  `share --label 'Cloudless deliverables'` → send URL (wire to EspoCRM
  contact notes). Folder shares support `publicUpload=true` for a file-drop
  inbox if ever needed.
- Talk consultations: `docker exec -u www-data nextcloud php occ talk:room:create`
  or UI → set room guest-accessible → share the public link on
  cloudless.gr/contact as the "no-account video call" option. Talk HPB +
  STUN verified working; restrictive-NAT clients may need TURN (CGNAT
  limitation documented in omv-nextcloud-ops).

### Nextcloud Assistant + DMR AI backend (live 2026-10-15)

- **`assistant` 3.5.0** + **`integration_openai` 4.5.2** installed; Assistant
  header menu enabled (`assistant assistant_enabled=1`).
- Backend is the **WSL-host DMR** via **`dmr-lan-proxy`** (compose service,
  `node:24` TCP forwarder): omv reaches it at
  `http://192.168.1.23:12436/engines/llama.cpp/v1`. `host.docker.internal` is
  invisible from LAN under WSL2 — the proxy is the bridge. LAN-only, no auth.
- Appconfig (`occ config:app:set integration_openai <k> --value=<v>`):
  `url` → the proxy URL · `service_name` → `DMR local — cu130` ·
  `api_key` → `dmr-local` (dummy; DMR ignores auth but the app wants non-empty)
  · `chat_endpoint_enabled=1` · `llm_provider_enabled=1` ·
  `analyze_image_provider_enabled=1` (qwen3-vl selectable per task) ·
  `request_timeout=600` · `max_tokens=4096` ·
  `default_completion_model_id=huggingface.co/unsloth/qwen3-4b-instruct-2507-gguf:Q4_K_M`
- **Model choice pitfall**: `ai/qwen3:8b-q4_K_M` is a reasoning model —
  burns tokens in `reasoning_content`, and a cold load + slow CPU generation
  exceeded the 240s default timeout (task fails `cURL 28, 0 bytes`). The
  4B **Instruct**-2507 model is the right default; keep timeout at 600s.
- **Test a task end-to-end**: `POST /ocs/v2.php/taskprocessing/schedule`
  JSON `{"type":"core:text2text","appId":"assistant","input":{"input":"…"}}`
  → poll `GET …/task/<id>`. Scheduled tasks run via nextcloud-cron (~5 min);
  force with `php -f /var/www/html/cron.php` (SynchronousBackgroundJob ids
  rotate — don't `background-job:execute` them).

### IntraVox intranet (live 2026-10-15)

- **`intravox` 3.1.2** installed/enabled — Nextcloud-native intranet at
  `https://cloud.cloudless.gr/apps/intravox/` (pages are plain folders+JSON in a
  Team folder; NC 34 + `groupfolders` 22.0.6 required — both satisfied).
- Auto-setup does **not** run on plain page GETs — the app 500s on
  `/api/pages/tree` until the backing Team folder exists. Manual bootstrap:
  `occ groupfolders:create IntraVox` (folder id 1), then
  `occ groupfolders:group 1 <group> read write delete share` — note the valid
  permission tokens are exactly `read write delete share` (`create`/`update`
  fail with "Unable to parse permissions input").
- Permission groups created manually (`occ group:add`): `IntraVox Admins`
  (read write delete share), `IntraVox Editors` (read write delete),
  `IntraVox Users` (read); `admin` group full. Both admin users are in
  IntraVox Admins.
- Demo data: bundled per-language packs (`de/en/fr/nl`) — import via
  `POST /apps/intravox/api/demo-data/import {"language":"en","mode":"overwrite"}`
  with the app password (OCS-APIRequest header). `overwrite` **wipes existing
  pages** in that language root; `skip_existing` preserves them.
- Page API works for scripting: `POST /apps/intravox/api/pages`
  `{id,title,language,parentPath?}` → 201; `GET /api/pages/tree?language=en`.
  The `/api/v1/pages` collection route 404s — use `/api/pages`.

## Nextcloud core upgrades (deliberately manual)

App updates are automated (`nextcloud-app-update.sh`, daily 05:15). **Core image upgrades are NOT** — a major bump runs `occ upgrade`, which can take minutes and can fail mid-migration.

Runbook (omv):
1. Snapshot first — the 03:15 backup already covers it, or `rsync` the workspace dir to the backup disk.
2. In `compose-files/workspace/docker-compose.yml`, bump the `nextcloud:` image tag ONE minor at a time (e.g. 35.x → 35.latest before any 36).
3. `docker compose up -d nextcloud` then watch: `docker logs -f nextcloud` until "upgrade done" or app starts.
4. Post-checks: `occ status`, `status.php` 200, `apps/intravox/api/health` 200, open `/apps/intravox` + `/apps/spreed` in a browser.
5. If `occ upgrade` reports a missing app incompatibility: `occ app:disable <app>`, retry upgrade, re-enable after.
6. Rollback: restore the snapshot, pin the previous image tag. Never skip majors (35→36→37, not 35→37).

## External TURN (blocked — one dashboard step)

CF Calls TURN app mint via API needs `Calls:Edit` scope the repo's
`CLOUDFLARE_API_TOKEN` lacks (verified 2026-11-05, auth error 10000).
Manual: dash.cloudflare.com → **Calls → Create app** → copy the
`turn:`/`turns:` URIs + credential → on omv:
`docker exec -u www-data nextcloud php occ talk:turn:add turns <host>:443 static <key>`
then verify with a call between two NAT-restricted clients.
Alternative: ask the ISP for a public IPv4 and run eturnal on 443.
Do NOT run TURN on omv behind CGNAT — it just relocates the unreachable point.

**Interim live fallback (2026-11-05)**: free public relay
`relay1.expressturn.com:3478` with static creds `efrei`/`home` added via
direct `oc_appconfig.spreed.turn_servers` JSON edit (occ can't set
username/password fields). Shared public relay — bandwidth-capped, no
SLA; replace with Cloudflare Calls `turns:`/443 once the Calls app exists.
