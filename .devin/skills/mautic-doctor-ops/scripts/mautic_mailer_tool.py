#!/usr/bin/env python3
"""Mautic native-mailer status/repair tool — secret-safe by construction.

Mautic 5/6 uses a single Symfony Mailer DSN (`mailer_dsn`). The 2026-12-02
config-volume incident proved that a recreated `local.php` can silently lose
that setting, leaving contacts/segments healthy while native campaign mail is
unconfigured. This tool inspects that surface and can write an env-backed DSN
without ever printing SMTP credentials.

Usage:
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py --json
  python3 .devin/skills/mautic-doctor-ops/scripts/mautic_mailer_tool.py --apply
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from datetime import UTC, datetime
from typing import Any

CONFIG_KEYS = ("mailer_dsn", "mailer_from_email", "mailer_from_name")
ENV_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD")


def run(cmd: list[str], *, input_text: str | None = None, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — tools report, never traceback for ops probes
        return subprocess.CompletedProcess(cmd, 999, "", str(exc))


def docker_exec(container: str, *args: str, input_text: str | None = None, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(2):
        cp = run(["docker", "exec", "-i", container, *args], input_text=input_text, timeout=timeout)
        last = cp
        if cp.returncode == 0 and (cp.stdout.strip() or cp.stderr.strip() or attempt == 1):
            return cp
        if cp.returncode not in (0, 999):
            return cp
        time.sleep(0.6)
    return last or subprocess.CompletedProcess(["docker", "exec", container, *args], 999, "", "no attempt ran")


def parse_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def probe() -> dict[str, Any]:
    php = r'''$p=[]; $f="/var/www/html/config/local.php";
if (file_exists($f)) { include $f; $p = isset($parameters) && is_array($parameters) ? $parameters : []; }
foreach (["mailer_dsn","mailer_from_email","mailer_from_name"] as $k) {
  echo "config_".$k."=".(array_key_exists($k,$p) && $p[$k] !== "" ? "set" : "missing").PHP_EOL;
}
echo "config_env_backed=".(file_exists($f) && strpos(file_get_contents($f),"getenv('SMTP_USER')") !== false ? "yes" : "no").PHP_EOL;
foreach (["SMTP_HOST","SMTP_PORT","SMTP_USER","SMTP_PASSWORD"] as $k) {
  echo "env_".$k."=".(getenv($k) !== false && getenv($k) !== "" ? "set" : "missing").PHP_EOL;
}
$h=getenv("SMTP_HOST") ?: "mail.cloudless.gr"; $pnum=(int)(getenv("SMTP_PORT") ?: 587);
$errno=0; $errstr=""; $s=@fsockopen($h,$pnum,$errno,$errstr,5);
echo "tcp=".($s ? "ok" : "fail").PHP_EOL;
if ($s) fclose($s);
echo "resolve=".trim((string)@gethostbyname($h)).PHP_EOL;
'''
    cp = docker_exec("mautic", "php", "-r", php, timeout=15)
    vals = parse_kv(cp.stdout)
    tls = {"tls_verify": "not-probed"}
    if vals.get("tcp") == "ok":
        host = "mail.cloudless.gr"
        cmd = (
            "printf 'QUIT\\r\\n' | timeout 10 openssl s_client -starttls smtp "
            f"-connect {host}:587 -servername {host} -verify_return_error 2>&1 | "
            "grep 'Verify return code' | tail -1"
        )
        cp_tls = docker_exec("mautic", "sh", "-c", cmd, timeout=14)
        m = re.search(r"Verify return code:\s*(\d+)", cp_tls.stdout)
        tls["tls_verify"] = "ok" if m and m.group(1) == "0" else "fail-or-unproven"
    return vals | tls | {"probe_error": cp.stderr[-200:] if cp.returncode != 0 else ""}


def evaluate(row: dict[str, Any]) -> tuple[str, list[str]]:
    problems: list[str] = []
    if row.get("config_mailer_dsn") != "set":
        problems.append("mailer_dsn missing")
    if row.get("config_mailer_from_email") != "set":
        problems.append("mailer_from_email missing")
    if row.get("config_env_backed") == "yes":
        missing_env = [k for k in ENV_KEYS if row.get(f"env_{k}") != "set"]
        if missing_env:
            problems.append("env missing: " + ",".join(missing_env))
    if row.get("tcp") != "ok":
        problems.append("SMTP TCP probe failed")
    elif row.get("tls_verify") not in ("ok", "not-probed"):
        problems.append("SMTP TLS verification failed")
    return ("ok" if not problems else "warn"), problems


def apply_repair() -> tuple[bool, str]:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    script = r'''set -eu
backup="/var/www/html/config/local.php.pre-mailer-__STAMP__.bak"
cp -p /var/www/html/config/local.php "$backup"
cat > /tmp/fix_mautic_mailer.php <<'PHP'
<?php
$f = '/var/www/html/config/local.php';
$s = file_get_contents($f);
if ($s === false) {
    fwrite(STDERR, "missing config\n");
    exit(2);
}
$keep = [];
foreach (explode("\n", $s) as $line) {
    if (preg_match("/'(mailer_dsn|mailer_from_email|mailer_from_name)'\s*=>/", $line)) {
        continue;
    }
    $keep[] = $line;
}
$s = implode("\n", $keep);
$insert =
    "    'mailer_dsn' => str_replace('%', '%%', sprintf('smtp://%s:%s@%s:%s', rawurlencode((string) getenv('SMTP_USER')), rawurlencode((string) getenv('SMTP_PASSWORD')), (string) getenv('SMTP_HOST'), (string) (getenv('SMTP_PORT') ?: '587'))),\n" .
    "    'mailer_from_email' => getenv('SMTP_USER') ?: 'tbaltzakis@cloudless.gr',\n" .
    "    'mailer_from_name' => 'Cloudless',\n";
$s = preg_replace('/\n\);\s*$/', "\n" . $insert . ");\n", $s, 1, $count);
if (!$count) {
    fwrite(STDERR, "could not find parameter array terminator\n");
    exit(3);
}
file_put_contents('/tmp/local.php.mailer', $s);
PHP
php /tmp/fix_mautic_mailer.php
php -l /tmp/local.php.mailer >/dev/null
cp /tmp/local.php.mailer /var/www/html/config/local.php
chown www-data:www-data /var/www/html/config/local.php
if command -v runuser >/dev/null 2>&1; then
  runuser -u www-data -- php /var/www/html/bin/console cache:clear --no-interaction >/dev/null
else
  su -s /bin/sh www-data -c 'php /var/www/html/bin/console cache:clear --no-interaction' >/dev/null
fi
echo "backup=$backup"
echo "applied=1"
'''
    script = script.replace("__STAMP__", stamp)
    cp = docker_exec("mautic", "sh", "-s", input_text=script, timeout=90)
    if cp.returncode != 0:
        return False, (cp.stderr or cp.stdout)[-400:]
    return True, cp.stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", action="store_true", help="backup and write env-backed mailer_dsn/from keys, then clear cache")
    args = ap.parse_args()

    before = probe()
    verdict, problems = evaluate(before)
    applied = False
    apply_error = ""
    after: dict[str, Any] | None = None
    if args.apply:
        applied, detail = apply_repair()
        if not applied:
            apply_error = detail
        after = probe()
        verdict, problems = evaluate(after)
    elif args.apply:
        after = before

    out = {
        "verdict": verdict,
        "problems": problems,
        "before": before,
        "applied": bool(args.apply and applied),
        "apply_error": apply_error,
        "after": after,
    }
    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(f"mautic mailer verdict: {verdict.upper()}")
        for key in ("config_mailer_dsn", "config_mailer_from_email", "config_env_backed", "env_SMTP_HOST", "env_SMTP_PORT", "env_SMTP_USER", "env_SMTP_PASSWORD", "tcp", "tls_verify"):
            print(f"{key}={before.get(key, 'unknown')}")
        if after and after != before:
            print("after: " + ",".join(f"{k}={after.get(k, 'unknown')}" for k in ("config_mailer_dsn", "config_mailer_from_email", "tcp", "tls_verify")))
        if problems:
            print("problems: " + "; ".join(problems))
        if apply_error:
            print("apply_error: " + apply_error)
        print("safety: no SMTP secret values are printed; --apply writes env-backed config only and never sends test mail")
    return 0 if verdict == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
