#!/usr/bin/env python3
"""Read-only Mautic/funnel-sync doctor, with an explicit repair mode.

The 2026-12-02 production failure class this detects:

  Mautic DB survived (schema + contacts are present), but the config volume
  was recreated with the stock docker-mautic local.php template. That template
  has DB env wiring but no site_url/api flags, so Mautic thinks it is not
  installed and 302s every API call to /index.php/installer. The hourly
  funnel-sync then exits with mautic_rc=1 even though EspoCRM/Postgres are fine.

Default mode is read-only. `--fix-config` is the only mutating mode; it backs
up local.php, writes a minimal config, clears cache as www-data, then re-probes.
It never drops/recreates the database and never sends campaign mail.

Usage:
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py --json
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py --fix-config
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from typing import Any

CONFIG_KEYS = (
    "db_driver",
    "db_host",
    "db_name",
    "site_url",
    "api_enabled",
    "api_enable_basic_auth",
    "trusted_proxies",
    "secret_key",
)


def run(
    cmd: list[str],
    *,
    timeout: int = 20,
    input_text: str | None = None,
    attempts: int = 1,
) -> subprocess.CompletedProcess[str]:
    """Run a command with small retry budget for Docker Desktop/WSL vsock flaps."""
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(max(1, attempts)):
        try:
            cp = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — doctor reports, never raises
            cp = subprocess.CompletedProcess(cmd, 999, "", str(exc))
        last = cp
        # Retry only transport-style failure/empty-success anomalies. Non-zero
        # output-bearing command failures are real evidence and returned at once.
        if cp.returncode == 0 and (cp.stdout.strip() or cp.stderr.strip() or attempt == attempts - 1):
            return cp
        if cp.returncode not in (0, 999):
            return cp
        if attempt < attempts - 1:
            time.sleep(0.7)
    return last or subprocess.CompletedProcess(cmd, 999, "", "no attempt ran")


def docker_exec(container: str, *args: str, timeout: int = 15, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return run(["docker", "exec", "-i", container, *args], timeout=timeout, input_text=input_text, attempts=2)


def parse_kv_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class Doctor:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def add(self, name: str, status: str, summary: str, **evidence: Any) -> None:
        row = {"name": name, "status": status, "summary": summary}
        if evidence:
            row["evidence"] = evidence
        self.checks.append(row)

    def worst(self) -> str:
        statuses = {c["status"] for c in self.checks}
        if "fail" in statuses:
            return "fail"
        if "warn" in statuses:
            return "warn"
        return "ok"


def container_rows() -> dict[str, dict[str, str]]:
    cp = run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}"], timeout=12, attempts=2)
    rows: dict[str, dict[str, str]] = {}
    for line in cp.stdout.splitlines():
        name, status = (line.split("|") + [""])[:2]
        rows[name] = {"status": status}
    return rows


def check_containers(d: Doctor) -> None:
    rows = container_rows()
    required = ("mautic", "mautic-db", "social-api", "social-worker-default")
    missing = [x for x in required if x not in rows]
    not_up = [x for x in required if x in rows and not rows[x]["status"].lower().startswith("up")]
    if missing or not_up:
        d.add("containers", "fail", f"missing={missing or '-'} not_up={not_up or '-'}", containers={k: rows.get(k) for k in required})
    else:
        d.add("containers", "ok", "mautic, mautic-db, social-api, and social-worker-default are up", containers={k: rows[k] for k in required})


def read_config_flags() -> tuple[dict[str, str], str]:
    php = r'''$p=[]; $f="/var/www/html/config/local.php";
if (file_exists($f)) { include $f; $p = isset($parameters) && is_array($parameters) ? $parameters : []; }
foreach (["db_driver","db_host","db_name","site_url","api_enabled","api_enable_basic_auth","trusted_proxies","secret_key"] as $k) {
  echo $k."=".(array_key_exists($k,$p) && $p[$k] !== "" && $p[$k] !== "temp" ? "set" : "missing").PHP_EOL;
}
echo "size=".((file_exists($f)?filesize($f):0)).PHP_EOL;
echo "keys=".count($p).PHP_EOL;
'''
    cp = docker_exec("mautic", "php", "-r", php, timeout=12)
    return parse_kv_lines(cp.stdout), cp.stderr.strip()


def check_config(d: Doctor) -> dict[str, str]:
    flags, err = read_config_flags()
    if not flags:
        d.add("config_shape", "fail", "cannot read /var/www/html/config/local.php", stderr=err[-300:])
        return {}
    missing = [k for k in CONFIG_KEYS if flags.get(k) != "set"]
    critical_missing = [k for k in ("site_url", "api_enabled", "api_enable_basic_auth", "trusted_proxies") if k in missing]
    if critical_missing:
        d.add(
            "config_shape",
            "fail",
            "local.php is the stock/incomplete shape; missing " + ",".join(critical_missing),
            flags=flags,
            note="db credentials may still be wired from MAUTIC_DB_* env; absence of site_url alone makes Mautic route to /installer",
        )
    else:
        d.add("config_shape", "ok", "local.php carries site_url, API basic auth, trusted proxies, and a real secret_key", flags=flags)
    return flags


def check_database(d: Doctor) -> dict[str, int | None]:
    php = r'''$p=[]; @include "/var/www/html/config/local.php"; $p=$parameters??[];
$h=$p["db_host"]??""; $u=$p["db_user"]??""; $pw=$p["db_password"]??""; $db=$p["db_name"]??""; $port=(int)($p["db_port"]??3306);
$m=@mysqli_connect($h,$u,$pw,$db,$port);
if(!$m){echo "connect=fail\n"; exit(0);} echo "connect=ok\n";
$qs=["tables"=>"SELECT count(*) FROM information_schema.tables WHERE table_schema=DATABASE()","leads"=>"SELECT count(*) FROM leads","lead_lists"=>"SELECT count(*) FROM lead_lists"];
foreach($qs as $name=>$q){$r=@mysqli_query($m,$q); if($r){$row=mysqli_fetch_row($r); echo $name."=".$row[0].PHP_EOL;} else {echo $name."=missing\n";}}
'''
    cp = docker_exec("mautic", "php", "-r", php, timeout=12)
    vals = parse_kv_lines(cp.stdout)
    out: dict[str, int | None] = {}
    for key in ("tables", "leads", "lead_lists"):
        try:
            out[key] = int(vals.get(key, "0") or 0)
        except Exception:
            out[key] = None
    if vals.get("connect") != "ok":
        d.add("database_survival", "fail", "cannot connect to Mautic DB through credentials resolved inside local.php", stderr=cp.stderr[-250:])
    elif (out.get("tables") or 0) < 50:
        d.add("database_survival", "fail", f"Mautic schema looks empty/incomplete: tables={out.get('tables')}", **out)
    else:
        d.add("database_survival", "ok", f"Mautic DB survived: tables={out.get('tables')}, contacts={out.get('leads')}, segments={out.get('lead_lists')}", **out)
    return out


def check_volume_persistence(d: Doctor) -> None:
    """Detect the incident root cause: image-created anonymous volumes.

    docker-mautic declares config/logs/media as image volumes. If compose does
    not mount explicit named volumes over those paths, every container recreate
    can attach a fresh anonymous volume and silently discard local.php.
    """
    cp = run(
        ["docker", "inspect", "mautic", "--format", "{{range .Mounts}}{{println .Destination .Name}}{{end}}"],
        timeout=12,
        attempts=2,
    )
    if cp.returncode != 0 or not cp.stdout.strip():
        d.add("volume_persistence", "warn", "could not inspect Mautic volume mounts", stderr=cp.stderr[-250:])
        return
    wanted = {
        "/var/www/html/config": "cu130-slim_mautic_config",
        "/var/www/html/var/logs": "cu130-slim_mautic_logs",
        "/var/www/html/docroot/media/files": "cu130-slim_mautic_media_files",
        "/var/www/html/docroot/media/images": "cu130-slim_mautic_media_images",
    }
    mounts: dict[str, str] = {}
    for line in cp.stdout.splitlines():
        dest, name = (line.strip().split(" ", 1) + [""])[:2]
        mounts[dest] = name
    missing = [dest for dest in wanted if not mounts.get(dest)]
    anonymous = [dest for dest in wanted if re.fullmatch(r"[0-9a-f]{64}", mounts.get(dest, ""))]
    wrong = [dest for dest in wanted if mounts.get(dest) and dest not in anonymous and mounts[dest] != wanted[dest]]
    if missing or anonymous:
        d.add(
            "volume_persistence",
            "fail",
            "config/media paths are missing or still anonymous; local.php can be lost on recreate",
            missing=missing,
            anonymous=anonymous,
            mounts={dest: mounts.get(dest) for dest in wanted},
        )
    elif wrong:
        d.add(
            "volume_persistence",
            "warn",
            "config/media paths are mounted but not on the canonical compose volume names",
            mounts={dest: mounts.get(dest) for dest in wanted},
        )
    else:
        d.add("volume_persistence", "ok", "config/logs/media are on explicit named compose volumes")


def probe_api(d: Doctor) -> dict[str, Any]:
    code = r'''import asyncio, json
import httpx
from app.services.mautic_client import _cfg, _headers
async def main():
    base,user,pw,host=_cfg()
    out={"configured":bool(base and user and pw), "base":base, "public_host":host}
    if not out["configured"]:
        print("PROBE "+json.dumps(out)); return
    async with httpx.AsyncClient(timeout=10, auth=(user,pw), headers=_headers(), follow_redirects=False) as c:
        r=await c.get(base+"/api/contacts", params={"limit":1,"minimal":"true"})
        out.update({"http_status":r.status_code,"location":r.headers.get("location",""),"content_type":r.headers.get("content-type",""),"body":r.text[:180]})
        if r.headers.get("content-type","").startswith("application/json"):
            try:
                data=r.json(); out["json_keys"]=sorted(data.keys())[:8]; out["total"]=data.get("total")
            except Exception as exc: out["json_error"]=str(exc)[:100]
    print("PROBE "+json.dumps(out, default=str))
asyncio.run(main())
'''
    cp = docker_exec("social-api", "python", "-c", code, timeout=18)
    line = next((ln for ln in cp.stdout.splitlines() if ln.startswith("PROBE ")), None)
    if not line:
        d.add("api_probe", "fail", "social-api could not execute the Mautic probe", stderr=(cp.stderr or cp.stdout)[-400:])
        return {}
    probe = json.loads(line[len("PROBE "):])
    status = probe.get("http_status")
    loc = probe.get("location") or ""
    if status == 200:
        d.add("api_probe", "ok", f"basic-auth contacts API returns 200; total={probe.get('total')}", **probe)
    elif status in (301, 302, 303, 307, 308) and "installer" in loc:
        d.add(
            "api_probe",
            "fail",
            "API redirects to /index.php/installer — Mautic is treating the surviving DB as uninstalled because local.php is incomplete",
            **probe,
        )
    elif status == 403:
        d.add("api_probe", "fail", "API reachable but disabled/forbidden — check api_enabled + api_enable_basic_auth", **probe)
    elif status == 401:
        d.add("api_probe", "fail", "API reachable but basic auth fails — check MAUTIC_USERNAME/MAUTIC_PASSWORD against the Mautic admin user", **probe)
    else:
        d.add("api_probe", "fail", f"unexpected API probe status {status}", **probe)
    return probe


def check_sync_evidence(d: Doctor) -> None:
    cp = run(["docker", "logs", "--since", "26h", "social-worker-default"], timeout=25)
    text = cp.stdout + cp.stderr
    sync_successes = len(re.findall(r"funnel_sync\.run_funnel_sync.*succeeded", text))
    mautic_rcs = re.findall(r"'mautic_rc':\s*(\d+)", text)
    if not mautic_rcs:
        d.add("sync_evidence", "warn", "no mautic_rc evidence in the last 26h of worker logs", sync_successes=sync_successes)
    elif mautic_rcs[-1] == "0":
        d.add("sync_evidence", "ok", "latest funnel-sync mautic leg succeeded", sync_successes=sync_successes, latest_mautic_rc="0")
    else:
        d.add("sync_evidence", "fail", f"latest funnel-sync mautic_rc={mautic_rcs[-1]}", sync_successes=sync_successes, latest_mautic_rc=mautic_rcs[-1])


def render_config(secret_hex: str) -> str:
    # Keep DB credentials environment-backed exactly like docker-mautic's
    # template; do not materialize MAUTIC_DB_PASSWORD into this repository or
    # the terminal. Mautic itself resolves getenv() at runtime.
    return f'''<?php
$parameters = array(
    'db_driver' => 'pdo_mysql',
    'db_host' => getenv('MAUTIC_DB_HOST') ?: file_get_contents(getenv('MAUTIC_DB_HOST_FILE')),
    'db_port' => getenv('MAUTIC_DB_PORT') ?: file_get_contents(getenv('MAUTIC_DB_PORT_FILE')),
    'db_name' => getenv('MAUTIC_DB_DATABASE'),
    'db_user' => getenv('MAUTIC_DB_USER') ?: file_get_contents(getenv('MAUTIC_DB_USER_FILE')),
    'db_password' => getenv('MAUTIC_DB_PASSWORD') ?: file_get_contents(getenv('MAUTIC_DB_PASSWORD_FILE')),
    'db_table_prefix' => null,
    'db_backup_tables' => 1,
    'db_backup_prefix' => 'bak_',
    'site_url' => getenv('MAUTIC_URL') ?: 'http://mautic.cloudless.gr',
    'api_enabled' => true,
    'api_enable_basic_auth' => true,
    'trusted_proxies' => array('0.0.0.0/0'),
    'secret_key' => '{secret_hex}',
);
'''


def fix_config(d: Doctor) -> None:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = f"/var/www/html/config/local.php.pre-doctor-{stamp}.bak"
    cp = docker_exec("mautic", "sh", "-c", f"cp -p /var/www/html/config/local.php {backup} && php -r 'echo bin2hex(random_bytes(32));'", timeout=12)
    secret = cp.stdout.strip().splitlines()[-1] if cp.returncode == 0 and cp.stdout.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", secret):
        d.add("repair", "fail", "could not backup local.php and generate an in-container secret_key; no config written", stderr=cp.stderr[-250:])
        return
    content = render_config(secret)
    cpw = docker_exec("mautic", "sh", "-c", "cat > /var/www/html/config/local.php && chown www-data:www-data /var/www/html/config/local.php", input_text=content, timeout=12)
    if cpw.returncode != 0:
        d.add("repair", "fail", "failed writing repaired local.php; backup retained", backup=backup, stderr=cpw.stderr[-250:])
        return
    clear_cmd = (
        "if command -v runuser >/dev/null 2>&1; then "
        "runuser -u www-data -- php /var/www/html/bin/console cache:clear --no-interaction; "
        "else su -s /bin/sh www-data -c 'php /var/www/html/bin/console cache:clear --no-interaction'; fi"
    )
    cpc = docker_exec("mautic", "sh", "-c", clear_cmd, timeout=45)
    d.add(
        "repair",
        "ok" if cpc.returncode == 0 else "warn",
        "wrote minimal repaired local.php after backup; cache clear " + ("succeeded" if cpc.returncode == 0 else "failed — run it as www-data, never root"),
        backup=backup,
        cache_stderr=cpc.stderr[-250:],
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--fix-config", action="store_true", help="backup and repair incomplete local.php, then re-probe (mutating)")
    args = ap.parse_args()

    d = Doctor()
    check_containers(d)
    flags = check_config(d)
    db = check_database(d)
    check_volume_persistence(d)
    probe = probe_api(d)
    check_sync_evidence(d)

    if args.fix_config:
        installer = (probe.get("location") or "").find("installer") >= 0
        db_survives = (db.get("tables") or 0) >= 50
        if not installer:
            d.add("repair_guard", "warn", "not repairing: API is not currently redirecting to the installer")
        elif not db_survives:
            d.add("repair_guard", "fail", "not repairing: DB does not look like a surviving Mautic schema; use a full install/restore runbook instead")
        elif flags.get("site_url") == "set" and flags.get("api_enabled") == "set":
            d.add("repair_guard", "warn", "not repairing: config already has site_url/api_enabled; inspect cache/proxy/auth instead")
        else:
            fix_config(d)
            # Re-probe after mutation; keep the pre-repair evidence above.
            d.add("post_repair_probe", "info", "re-running config/API probes after repair")
            check_config(d)
            probe_api(d)
            check_sync_evidence(d)
    else:
        installer = (probe.get("location") or "").find("installer") >= 0
        db_survives = (db.get("tables") or 0) >= 50
        if installer and db_survives:
            d.add(
                "remediation",
                "info",
                "config-only repair is viable: DB schema/data survived; do NOT reinstall over it. Run with --fix-config to backup + restore minimal local.php, or paste the runbook from the skill.",
            )

    verdict = d.worst()
    if args.json:
        print(json.dumps({"verdict": verdict, "checks": d.checks}, indent=2, default=str))
    else:
        print(f"mautic doctor verdict: {verdict.upper()}")
        for c in d.checks:
            print(f"[{c['status']:4}] {c['name']}: {c['summary']}")
        print("\nSafety: default mode is read-only. --fix-config writes /var/www/html/config/local.php inside the mautic container only after a timestamped backup; it never reinstalls or drops the database.")
    return 1 if verdict == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
