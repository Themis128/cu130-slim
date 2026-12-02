# mautic-doctor-ops

Diagnose and safely repair the Mautic failure class that breaks the CRM leg of
the funnel: **the MariaDB schema/data survived, but the Mautic config volume
was recreated with the stock docker-mautic `local.php` template**.

Use this when `funnel_sync` reports `mautic_rc=1`, Mautic contacts/segments
suddenly read as zero, or every container-direct API call redirects to
`/index.php/installer`. For normal Mautic API usage read `mautic-ops` first;
this skill is the incident doctor/repair runbook.

## Research / upstream facts

Verified against current docker-mautic documentation and source:

- docker-mautic persists `config/`, `var/logs/`, and `docroot/media/` as
  separate volumes. Recreating the container is safe only if the **config
  volume** survives.
- The startup script creates a template `local.php` only when the file is
  absent. That template wires DB settings from `MAUTIC_DB_*` but does **not**
  mean installation is complete.
- docker-mautic decides "installed" by checking that both
  `$parameters['db_driver']` and `$parameters['site_url']` are non-empty
  (`wait_for_mautic_install.sh`). If `site_url` is absent it waits/skips
  migrations and the web app routes to the installer.
- Mautic community reports match this exact incident: database still filled,
  container recreated, `/installer` redirect. Reinstalling over the surviving
  database is the wrong first move.
- A minimal Mautic 5/6 local config carries db settings plus `site_url`,
  `secret_key`, and (for this stack's basic-auth integration) `api_enabled`,
  `api_enable_basic_auth`, and `trusted_proxies`.

## Canonical doctor

```bash
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py --json
```

Default mode is read-only. It checks:

1. `mautic`, `mautic-db`, `social-api`, and `social-worker-default` are up.
2. `/var/www/html/config/local.php` key shape without printing values:
   `db_driver`, `db_host`, `db_name`, `site_url`, `api_enabled`,
   `api_enable_basic_auth`, `trusted_proxies`, `secret_key`.
3. Whether the database survived, by connecting **from the mautic container**
   with credentials resolved inside `local.php` and counting schema tables,
   contacts (`leads`), and segments (`lead_lists`).
4. The real API path used by SocialAuto (`http://mautic:80/api/contacts` with
   canonical Host/X-Forwarded-Proto headers), detecting installer redirects,
   disabled API, auth failure, or healthy JSON.
5. Latest worker-log evidence for `mautic_rc` in `run_funnel_sync`.

## Verified production diagnosis — 2026-12-02

```text
mautic doctor verdict: FAIL
containers: ok
config_shape: FAIL — missing site_url, api_enabled, api_enable_basic_auth, trusted_proxies
database_survival: OK — tables=126, contacts=6, segments=4
api_probe: FAIL — 302 to http://mautic.cloudless.gr/index.php/installer
sync_evidence: FAIL — latest funnel-sync mautic_rc=1
remediation: config-only repair is viable; do NOT reinstall over the surviving DB
```

Root cause: `local.php` was only the 568-byte stock template dated Nov 27.
The DB was not empty. This is why Mautic reported `configured: True` in env
terms but `contacts: 0`/installer behavior in practice.

Resolution executed later on 2026-12-02: `--fix-config` backed up the stock
file as `local.php.pre-doctor-20261202T200853Z.bak`, wrote the minimal config,
cleared cache as `www-data`, and the API probe changed from installer 302 to
200 JSON. The 20:20 UTC hourly funnel-sync then completed all four legs green
(`mautic_rc=0`, `lake_rc=0`, `dbt_rc=0`, `funnel_state_rc=0`) and synced 21
email-bearing EspoCRM leads into Mautic (`contacts=27`; CRM Warm=21,
CRM Sync=25, with 6 pre-existing contacts still present).

The incident root cause was durable-config loss, not application failure:
docker-mautic declares `/var/www/html/config`, `/var/www/html/var/logs`, and
`docroot/media/{files,images}` as image volumes, while compose previously
mounted only `mautic_data:/var/www/html`. Recreates therefore attached fresh
anonymous volumes over those paths. The follow-up fix copies the live anonymous
volumes into named volumes and mounts them explicitly in `docker-compose.yml`
as `mautic_config`, `mautic_logs`, `mautic_media_files`, and
`mautic_media_images`; the doctor's `volume_persistence` check now fails if
those paths ever regress to anonymous volumes.

Contact-count interpretation: the first post-repair sync read 726 EspoCRM
leads but skipped 705 because 700 have no email address and 5 match deliberate
junk/internal filters. Only 21 were syncable. Thus `contacts=27` is evidence
of successful repopulation of the email-bearing subset, not proof that the
CRM has 27 total leads.

## Repair decision tree

### A. Installer redirect + `tables >= 50` + contacts/segments exist

This is a **config-only outage**. Do not run `mautic:install` over the DB.
Repair `local.php`, clear cache as `www-data`, and re-probe.

Preferred path:

```bash
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py --fix-config
```

`--fix-config` is deliberately explicit. It:

- writes a timestamped backup beside the config (`local.php.pre-doctor-*.bak`),
- generates a new random `secret_key` inside the container without printing it,
- preserves environment-backed DB wiring (`getenv('MAUTIC_DB_*')`),
- writes `site_url` from `MAUTIC_URL`,
- enables basic-auth API and trusted proxies,
- clears cache as `www-data` (never as root),
- re-runs the config/API/sync evidence probes.

### B. Installer redirect + database empty/incomplete

The DB did not survive. A config repair cannot recover contacts or segments.
Use a full restore/reinstall runbook, then re-sync contacts from EspoCRM with
`scripts/mautic_sync.py --apply`. Expect tier segments and campaign state to
need explicit rebuild/review.

### C. API 403 after config is complete

`api_enabled` or `api_enable_basic_auth` is false/missing, or cache is stale.
Do not recreate the container; fix config and clear cache as `www-data`.

### D. API 401 after config is complete

Mautic is installed but the basic-auth user/password in
`MAUTIC_USERNAME`/`MAUTIC_PASSWORD` does not match a Mautic admin API user.
Rotate/update the credential through the secret store; never print it.

### E. 301/500 despite correct config

Recheck `trusted_proxies`, Host/X-Forwarded-Proto behavior, and cache
ownership. `cache:clear` as root can recreate root-owned serializer cache and
cause POST 500s; if that happened, repair ownership:

```bash
docker exec mautic chown -R www-data:www-data /var/www/html/var/cache /var/www/html/var/logs
```

## Why not just run the installer?

`mautic:install` is correct for a truly empty database. In this incident the
schema is present and contains production contacts/segments. Installer-driven
recreation risks overwriting or diverging state. The desired minimal repair is
the configuration that proves the existing installation is installed:
`db_driver` + `site_url` plus the stack's API/proxy keys.

## Secret-key and lost-settings caveat

The lost original `secret_key` cannot be reconstructed if no backup of the old
`local.php` exists. Generating a new key may invalidate old signed/encrypted
Mautic URLs or hashes. That is acceptable for the small verified contact set
but must be a conscious decision.

The same config loss also discards Mautic UI/sender/mailer customizations
that were stored only in `local.php`. The minimal repair is sufficient for the
current SocialAuto use case (contacts + tier segments through the API), but do
not assume Mautic-side campaign mail settings survived; verify mailer/from
configuration before relying on native Mautic campaign sends.

## Native mailer tool

Mautic 5/6 uses Symfony Mailer and one `mailer_dsn` key. Diagnose or repair
that surface with:

```bash
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py --apply
```

Default mode is read-only and secret-safe: it reports only whether SMTP env
vars are set, TCP/TLS reachability, and whether config keys exist. `--apply`
backs up `local.php`, rewrites only `mailer_dsn`, `mailer_from_email`, and
`mailer_from_name` as env-backed PHP expressions, clears cache as `www-data`,
and never sends test mail.

Verified production state after the 2026-12-02 repair:

```text
mautic mailer verdict: OK
config_mailer_dsn=set
config_mailer_from_email=set
config_env_backed=yes
env_SMTP_HOST/PORT/USER/PASSWORD=set
tcp=ok
tls_verify=ok
```

Important Symfony parameter edge case: rawurlencode produces `%` escapes in
the DSN, but `%` is also Symfony's parameter delimiter. Mautic's own migration
therefore writes `%` as `%%` in config parameters. The tool wraps the DSN in
`str_replace('%', '%%', sprintf(...))`; without that, cache clear fails with
a non-existent parameter error derived from the percent-encoded credentials.
Do not hand-write the unescaped form.

Compose carries `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, and `SMTP_PASSWORD`
into both `mautic` and `mautic-cron`, and maps `mail.cloudless.gr` to the LAN
mail host because the public host does not expose a working `:587` path.

The doctor therefore requires explicit `--fix-config`; it does not mutate in
default mode.

## After repair — validation contract

Run all four:

```bash
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --no-preview
docker exec social-api python -c "import asyncio,json; from app.services.mautic_client import funnel_state; print(json.dumps(asyncio.run(funnel_state()),default=str))"
```

Pass criteria:

- `api_probe` returns 200 JSON, not installer HTML.
- `database_survival` still shows the same table/contact counts.
- `volume_persistence` is ok: config/logs/media resolve to explicit named
  volumes, never 64-hex anonymous volume names.
- `mautic_mailer_tool.py` is ok before relying on Mautic-native sends:
  env-backed `mailer_dsn`/sender keys present, SMTP TCP and TLS verified.
- The next hourly `run_funnel_sync` reports `mautic_rc=0`.
- `funnel_state()` shows contacts/segments rather than an empty list.
- No cache/write 500s on POST upsert probes.

## Hard safety rules

- Never print `MAUTIC_PASSWORD`, DB passwords, secret keys, or `.env` blobs.
- Never drop/recreate the Mautic database as a first-line repair.
- Never clear cache as root without repairing ownership afterwards.
- Do not trigger a Mautic campaign send merely to test API health. Contact
  upsert/sync can be state-changing; use read-only probes unless the user asked
  for repair validation.
