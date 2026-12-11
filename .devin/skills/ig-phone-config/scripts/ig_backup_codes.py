#!/usr/bin/env python3
"""ig_backup_codes.py — generate FRESH Instagram backup codes from the phone's
logged-in IG app (Accounts Center > Password and security > Two-factor
authentication > <account> > Backup codes) and store them canonically.

Why: Meta login 2FA offers WhatsApp/SMS codes that never arrive for this
account, and TOTP seeds are rejected — fresh backup codes are the only
unattended lane left (verified need 2026-11-23).

Usage:
  ig_backup_codes.py                 # full drive: ensure cloudless.gr active,
                                     # navigate, generate, save codes
  ig_backup_codes.py --codes-file=F  # custom output (default ~/ig_backup_codes.enc)
  ig_backup_codes.py --skip-menu     # skip profile->menu nav (already on IG Settings)
  ig_backup_codes.py --decrypt [F]   # decrypt the enc file to STDOUT (ephemeral
                                     # use only — never redirect to a plaintext file)

Codes are stored via cred_set.py META_BACKUP_CODES (comma-separated
`NNNN NNNN` pairs — the .env mirror format) plus a direct .env mirror sync,
and written to the output file ENCRYPTED (openssl aes-256-cbc pbkdf2,
passphrase = RESTIC_CONFIG_BACKUP_PASSWORD read from .env at runtime —
never written to disk, never in argv). Plaintext-at-rest backup codes are
forbidden everywhere (user directive 2026-12-06). If the passphrase is
unavailable, NO file is written — store-only with a warning. Never printed
to stdout (only count), except the explicit --decrypt mode.

Requires: phone unlocked, not covered, IG installed; reuses
ig_acct_drive.py primitives (same ADB/wireless config).
"""
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SWITCH_DIR = os.path.expanduser(
    "~/cu130-slim/.devin/skills/ig-account-switch-ops/scripts")
sys.path.insert(0, SWITCH_DIR)
import ig_acct_drive as D  # noqa: E402

CRED_SET = os.path.expanduser(
    "~/cu130-slim/.devin/skills/platform-cred-store-ops/scripts/cred_set.py")
OUT = os.path.expanduser("~/ig_backup_codes.enc")
ENV_FILE = os.path.expanduser("~/cu130-slim/.env")


def enc_passphrase():
    """RESTIC_CONFIG_BACKUP_PASSWORD from .env — fleet encryption secret.
    Returns None if unavailable (caller must then skip file output)."""
    try:
        with open(ENV_FILE) as f:
            for line in f:
                if line.startswith("RESTIC_CONFIG_BACKUP_PASSWORD="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def write_encrypted(path, plaintext):
    """openssl aes-256-cbc pbkdf2 encrypted-at-rest write. Passphrase goes
    via a child-only env var (openssl -pass env:) — never argv, never disk.
    Returns True on success, False (with warning) if no passphrase."""
    pw = enc_passphrase()
    if not pw:
        print("WARN: RESTIC_CONFIG_BACKUP_PASSWORD not in .env — "
              "skipping file output (store-only). Plaintext fallback is "
              "FORBIDDEN (directive 2026-12-06).")
        return False
    env = dict(os.environ)
    env["_IGBK_PW"] = pw
    p = subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "210000",
         "-salt", "-out", path, "-pass", "env:_IGBK_PW"],
        input=plaintext, text=True, capture_output=True, timeout=30, env=env)
    env.pop("_IGBK_PW", None)
    if p.returncode != 0:
        print("openssl enc failed:", p.stderr[-200:])
        return False
    os.chmod(path, 0o600)
    return True


def decrypt_file(path):
    """Ephemeral decrypt to stdout — for interactive use only."""
    pw = enc_passphrase()
    if not pw:
        print("no passphrase in .env", file=sys.stderr)
        return 1
    env = dict(os.environ)
    env["_IGBK_PW"] = pw
    p = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "210000",
         "-in", path, "-pass", "env:_IGBK_PW"],
        capture_output=True, text=True, timeout=30, env=env)
    if p.returncode != 0:
        print("decrypt failed:", p.stderr[-200:], file=sys.stderr)
        return 1
    sys.stdout.write(p.stdout)
    return 0

# Ordered tap-path from the profile ☰ menu to the backup-codes screen.
# optional=True steps are skipped (with a warning) when the screen is already
# past them — e.g. this Meta Account scopes 2FA per login context, so the
# "cloudless.gr" account row does not always exist.
PATH = [
    (r"accounts center|meta account", "Accounts Center entry", False),
    (r"(password and security|login and security)", "Password and security", False),
    (r"two-factor authentication|two factor", "Two-factor authentication", False),
    (r"cloudless\.gr", "cloudless.gr account row", True),
    (r"additional methods|more methods|backup codes", "Backup codes area", False),
    (r"get new codes|get backup codes|generate|continue", "Generate/continue", False),
]


def labeled_nodes(dev):
    xml = D.dump(dev)
    return D.node_boxes(xml) if xml else []


def tap_needle(dev, pattern, timeout=8, desc="", ymax=None):
    """Find labeled node matching regex; tap center; return label or None."""
    rx = re.compile(pattern, re.I)
    deadline = time.time() + timeout
    while time.time() < deadline:
        for label, cx, cy, x1, y1, x2, y2 in labeled_nodes(dev):
            if ymax is not None and cy > ymax:
                continue
            if rx.search(label):
                D.tap_xy(dev, cx, cy)
                print(f"  tap '{desc or label[:40]}' @({cx},{cy})")
                return label
        time.sleep(1.5)
    print(f"  MISS: {desc or pattern}")
    return None


def ensure_ig(dev):
    # IG restores its deep state (e.g. Accounts Center) on relaunch, which
    # false-fails the active-account probe that expects the main UI.
    # Force-stop first so the app cold-starts on the home feed. (2026-12-10)
    D.sh(f"adb -s {dev} shell am force-stop com.instagram.android", dev)
    time.sleep(1)
    D.sh(f"adb -s {dev} shell monkey -p com.instagram.android "
         "-c android.intent.category.LAUNCHER 1", dev)
    time.sleep(12)


def active_account(dev):
    out = subprocess.run(
        ["python3", os.path.join(SWITCH_DIR, "ig_acct_drive.py"),
         "account"], capture_output=True, text=True, timeout=30)
    return (out.stdout + out.stderr).strip()


def switch_to_cloudless(dev):
    out = subprocess.run(
        ["python3", os.path.join(SWITCH_DIR, "ig_acct_drive.py"),
         "switch", "cloudless.gr"], capture_output=True, text=True,
        timeout=150)
    print((out.stdout + out.stderr)[-500:])
    s = (out.stdout + out.stderr).lower()
    return "cloudless" in s and "dead" not in s and "timeout" not in s


def open_menu(dev):
    """Profile tab -> Options (top-right hamburger ~y150)."""
    tap_needle(dev, r"^profile$", timeout=5, desc="Profile tab", ymax=2205)
    time.sleep(2)
    hit = tap_needle(dev, r"options|menu", timeout=5, desc="Options",
                     ymax=300)
    if not hit:
        D.tap_xy(dev, 1010, 150)
        print("  tap Options fallback coords")
    time.sleep(3)


def extract_codes(dev):
    """Return backup codes in canonical storage form: comma-separated
    `NNNN NNNN` pairs (the .env / META_BACKUP_CODES format). Meta renders
    numeric codes as spaced pairs — they must NOT be joined into 8 digits."""
    text = D.screen_text(dev)
    pairs = [f"{a} {b}" for a, b in
             re.findall(r"\b(\d{4})\s+(\d{4})\b", text)]
    alpha = [c for c in re.findall(r"\b[A-Z0-9]{8}\b", text)
             if re.search(r"[A-Z]", c) and re.search(r"\d", c)]
    seen, out = set(), []
    for c in pairs + alpha:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out, text


# Mirrors are resolved relative to THIS checkout (parents[3] = repo root) so
# the script realigns whichever copy it runs from — the WSL and Windows
# checkouts are distinct files. Hardcoded ~/cu130-slim paths only cover the
# Windows checkout when running under Windows python; they missed the WSL
# .env on 2026-12-11 and left store↔mirror drift. (2026-12-11)
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(HERE))))
ENV_MIRRORS = [
    os.path.join(_REPO, ".env"),
    os.path.join(_REPO, "deploy", "socialauto-standalone", ".env"),
    os.path.expanduser("~/cu130-slim/.env"),
    os.path.expanduser("~/cu130-slim/deploy/socialauto-standalone/.env"),
]


def sync_env_mirrors(codes_str):
    """cred_set does not realign META_BACKUP_CODES into .env mirrors (the key
    is outside its inventory) — update both by hand so store↔mirror parity
    holds. codes_str is the canonical comma-separated value."""
    for path in ENV_MIRRORS:
        try:
            with open(path) as f:
                s = f.read()
            s2, n = re.subn(r'(?m)^META_BACKUP_CODES=.*$',
                            "META_BACKUP_CODES='" + codes_str + "'", s)
            if n:
                with open(path, "w") as f:
                    f.write(s2)
                print(f"  env mirror updated: {path}")
            else:
                print(f"  WARN: no META_BACKUP_CODES line in {path}")
        except OSError as e:
            print(f"  WARN: env mirror {path}: {e}")


def store_codes(codes):
    """codes = list of canonical code strings -> store as a JSON array of
    joined 8-digit strings. That is the contract the heal lane
    (ig_oauth_2fa_drive.api_secret_codes / consume_backup_code) parses:
    json.loads(decrypt_secret(...)) then fills the code verbatim into IG's
    8-digit input. A comma-separated plaintext value silently kills the
    lane (parse error -> zero remaining codes); verified 2026-12-10."""
    import json as _json
    value = _json.dumps([c.replace(" ", "") for c in codes])
    try:
        p = subprocess.run(
            ["python3", CRED_SET, "META_BACKUP_CODES", "--value-stdin"],
            input=value, text=True, capture_output=True, timeout=60)
        print("cred_set:", "ok" if p.returncode == 0 else p.stderr[-200:])
        # cred_set exits 1 whenever its audit finds ANY divergence (even
        # unrelated keys) — the write itself reports {'d1':..., 'postgres':...}.
        # Mirror sync must never be gated on that exit code. (2026-12-10)
        sync_env_mirrors(value)
    except Exception as e:
        print("cred_set failed:", e)


def main():
    global OUT
    args = sys.argv[1:]
    if "--decrypt" in args:
        idx = args.index("--decrypt")
        path = args[idx + 1] if idx + 1 < len(args) and not args[idx + 1].startswith("--") else OUT
        path = os.path.expanduser(path)
        return decrypt_file(path)
    for a in args:
        if a.startswith("--codes-file="):
            OUT = a.split("=", 1)[1]
    dev = D.pick_device()
    ensure_ig(dev)  # launch first — preflight() itself requires IG in focus
    ok, why = D.preflight(dev)  # returns (ok, reason) tuple — never bare False (2026-12-10)
    if not ok:
        print("PREFLIGHT FAIL:", why)
        return 2
    acc = active_account(dev)
    print("active account probe:", acc[:120])
    if "cloudless" not in acc.lower():
        print("switching to cloudless.gr…")
        if not switch_to_cloudless(dev):
            print("SWITCH FAILED/SESSION_DEAD — resolve IG session first")
            return 3
        time.sleep(8)
    if "--skip-menu" not in args:
        open_menu(dev)
    for pat, desc, optional in PATH:
        hit = tap_needle(dev, pat, timeout=8, desc=desc)
        if hit and desc == "Accounts Center entry":
            # Meta shows an "in this meta account" profile picker when the
            # Meta Account scopes multiple profiles — select the cloudless.gr
            # Instagram row before Password and security can exist.
            time.sleep(2)
            if "in this meta account" in D.screen_text(dev).lower():
                pick = tap_needle(dev, r"cloudless\.gr, instagram|cloudless\.gr",
                                  timeout=6, desc="picker cloudless.gr row")
                if pick:
                    time.sleep(3)
        if not hit:
            # One back-navigation retry — Accounts Center shows interstitials
            # (e.g. the "supervision for teen accounts" page) that a single
            # back press clears back to a matchable screen.
            print("  MISS -> back + retry")
            D.sh(f"adb -s {dev} shell input keyevent 4", dev)
            time.sleep(2.5)
            hit = tap_needle(dev, pat, timeout=8, desc=desc + " (retry)")
        if not hit:
            if optional:
                print(f"  SKIP optional step: {desc}")
                continue
            print("--- screen now:", D.screen_text(dev)[:400])
            return 5
        time.sleep(3)
    time.sleep(2)
    codes, text = extract_codes(dev)
    if len(codes) < 4:
        tap_needle(dev, r"done|show codes|continue|got it", timeout=4,
                   desc="final")
        time.sleep(2)
        codes, text = extract_codes(dev)
    print(f"codes found: {len(codes)}")
    if codes:
        canonical = ",".join(codes)
        if write_encrypted(OUT, canonical + "\n"):
            print(f"wrote {OUT} (0600, encrypted)")
        store_codes(codes)
        # Legacy plaintext artifact from pre-directive runs must not linger.
        legacy = os.path.expanduser("~/ig_backup_codes.txt")
        if os.path.exists(legacy):
            try:
                os.remove(legacy)
                print("removed legacy plaintext ~/ig_backup_codes.txt")
            except OSError:
                pass
        return 0
    print("--- screen text tail:", text[-500:])
    return 6


if __name__ == "__main__":
    sys.exit(main())
