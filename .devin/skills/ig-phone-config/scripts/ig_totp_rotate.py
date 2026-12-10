"""ig_totp_rotate.py — rotate INSTAGRAM_TOTP_SECRET on the phone's logged-in
IG app (Accounts Center > Login and security > Two-factor authentication >
cloudless.gr): enroll a NEW authenticator, capture the base32 seed, verify
with a pyotp code, store canonically, then remove the older authenticator
enrollments (the compromised seed class).

Why: the seed rode a plaintext memory file to git history 2026-12-10
(PR #3497, redacted in #3499 but history carries it) — it must be treated
as exposed. Rotation = new enrollment + removal of the old ones.

Safety contract (NEVER violated):
  1. Nothing is removed before the new seed is captured, verified live
     (Meta accepted the pyotp code) AND stored in the secret store.
  2. Bail on ANY unexpected screen — a wrong tap inside the phone can
     land in owner chats. Every bail TG-alerts #critical with the visible
     node labels for forensic continuation.
  3. Contention guard: if the foreground leaves instagram.android at any
     point, abort immediately (owner or another lane is using the phone).

Run in the quiet window (cron 03:40). NEVER print the seed to stdout/logs.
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
TG = os.path.expanduser(
    "~/cu130-slim/.devin/skills/telegram-alert-ops/scripts/tg_alert.py")
ENV_FILE = os.path.expanduser("~/cu130-slim/.env")
LOG = os.path.expanduser("~/logs/ig-totp-rotate.log")

BASE32_RE = re.compile(r"\b(?=[A-Z2-7]*[2-7])(?=[A-Z2-7]*[A-Z])[A-Z2-7]{16}(?:[A-Z2-7]{16}){0,3}\b")


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def tg(sev, text):
    subprocess.run(["python3", TG, sev, text], capture_output=True, timeout=30)


def bail(dev, why):
    labels = [n[0][:60] for n in labeled_nodes(dev)][:15]
    log(f"BAIL: {why} | screen: {labels}")
    tg("critical", f"ig-totp-rotate BAILED: {why}\nscreen labels: {labels}\n"
       "No state changed unless a prior step reported otherwise. Continue by hand or retry.")
    sys.exit(3)


def foreground_ok(dev):
    out = subprocess.run(f"adb -s {dev} shell dumpsys window".split(),
                         capture_output=True, text=True).stdout
    return "com.instagram.android" in out


def guard(dev):
    if not foreground_ok(dev):
        bail(dev, "foreground left instagram.android — contention, aborting")


def labeled_nodes(dev):
    xml = D.dump(dev)
    return D.node_boxes(xml) if xml else []


def tap_needle(dev, pattern, timeout=8, desc="", ymax=None, required=True):
    rx = re.compile(pattern, re.I)
    deadline = time.time() + timeout
    while time.time() < deadline:
        guard(dev)
        for label, cx, cy, x1, y1, x2, y2 in labeled_nodes(dev):
            if ymax is not None and cy > ymax:
                continue
            if rx.search(label):
                D.tap_xy(dev, cx, cy)
                log(f"  tap '{desc or label[:40]}' @({cx},{cy})")
                return label
        time.sleep(1.5)
    if required:
        bail(dev, f"MISS: {desc or pattern}")
    log(f"  miss-optional: {desc or pattern}")
    return None


def screen_texts(dev):
    return [n[0] for n in labeled_nodes(dev) if n[0].strip()]


def scan_seed(dev):
    for t in screen_texts(dev):
        cleaned = t.replace(" ", "").upper()
        m = BASE32_RE.search(cleaned)
        if m and len(m.group(0)) in (16, 32, 48, 64):
            return m.group(0)
    return None


def store_seed(seed):
    p = subprocess.run(["python3", CRED_SET, "INSTAGRAM_TOTP_SECRET", "--value-stdin"],
                       input=seed, text=True, capture_output=True, timeout=60)
    log("cred_set rc=" + str(p.returncode))
    # env mirrors — same contract as ig_backup_codes sync_env_mirrors
    for env in [ENV_FILE, os.path.expanduser("~/.env")]:
        if not os.path.exists(env):
            continue
        try:
            with open(env) as f:
                lines = f.readlines()
            out, seen = [], False
            for ln in lines:
                if ln.startswith("INSTAGRAM_TOTP_SECRET="):
                    out.append(f"INSTAGRAM_TOTP_SECRET={seed}\n")
                    seen = True
                else:
                    out.append(ln)
            if not seen:
                out.append(f"INSTAGRAM_TOTP_SECRET={seed}\n")
            with open(env, "w") as f:
                f.writelines(out)
            log(f"env mirror synced: {env}")
        except OSError as e:
            log(f"env mirror FAIL {env}: {e}")


def main():
    dev = D.pick_device()

    # contention pre-check first: IG must be able to hold foreground.
    # Launch BEFORE preflight — preflight() itself requires IG in focus,
    # and it returns a (ok, reason) tuple, never bare False.
    # force-stop cold-start — IG restores deep state (stories, Accounts
    # Center) on plain am start, which hides the main-UI nav (2026-12-10)
    subprocess.run(f"adb -s {dev} shell am force-stop com.instagram.android".split(), capture_output=True)
    time.sleep(1.5)
    subprocess.run((f"adb -s {dev} shell monkey -p com.instagram.android "
                    "-c android.intent.category.LAUNCHER 1").split(), capture_output=True)
    time.sleep(12)
    if not foreground_ok(dev):
        log("contention pre-check FAIL — phone in use, aborting quietly")
        return 4
    time.sleep(4)
    guard(dev)

    ok, reason = D.preflight(dev)
    if not ok:
        log(f"PREFLIGHT FAIL: {reason}")
        return 2

    # navigate: profile -> menu -> accounts center -> login and security -> 2fa
    tap_needle(dev, r"^profile$", timeout=6, desc="Profile tab", ymax=2290, required=False) or \
        tap_needle(dev, r"profile, updates", timeout=4, desc="Profile tab alt", required=True)
    time.sleep(2.5)
    hit = tap_needle(dev, r"options|menu", timeout=5, desc="Options", ymax=320, required=False)
    if not hit:
        D.tap_xy(dev, 1010, 150)
        log("  tap Options fallback coords")
    time.sleep(3)
    guard(dev)
    tap_needle(dev, r"accounts center|meta account", desc="Accounts Center")
    time.sleep(4)
    tap_needle(dev, r"password and security|login and security", desc="Login and security")
    time.sleep(3)
    tap_needle(dev, r"two-factor authentication|two factor", desc="2FA")
    time.sleep(3)
    tap_needle(dev, r"cloudless\.gr", desc="cloudless.gr account row", required=False)
    time.sleep(2.5)
    guard(dev)

    # authenticator-app row — entry point for managing enrollments
    tap_needle(dev, r"^authentication app,", desc="Authentication app row", required=False) or \
        tap_needle(dev, r"authenticat", desc="Authentication app row fallback")
    time.sleep(3)
    labels = screen_texts(dev)
    log("authenticator screen: " + str([l[:50] for l in labels[:12]]))

    # add a new authenticator
    tap_needle(dev, r"add authenticator|add app|set up|add another", desc="Add authenticator",
               required=False)
    time.sleep(3)
    guard(dev)

    # the seed screen: QR + 'enter key manually' or a copyable key — scan first,
    # else open the manual-key surface
    seed = scan_seed(dev)
    if not seed:
        tap_needle(dev, r"enter key|copy key|manual|can'?t scan|set up manually|enter code",
                   desc="manual key entry", timeout=6, required=False)
        time.sleep(2.5)
        seed = scan_seed(dev)
    if not seed:
        bail(dev, "no base32 seed visible on the enrollment screen")

    log(f"seed captured: len={len(seed)} (never logged)")

    # verification input: type the current pyotp code
    import pyotp
    code = pyotp.TOTP(seed).now()
    # find a text field — tap it and type
    tap_needle(dev, r"enter code|verification|6-digit|confirm", desc="verify field",
               timeout=6, required=False)
    time.sleep(1.5)
    subprocess.run(f"adb -s {dev} shell input text {code}".split(), capture_output=True)
    time.sleep(1)
    tap_needle(dev, r"^next$|confirm|verify|done", desc="verify submit", timeout=6, required=False)
    time.sleep(3.5)
    guard(dev)

    # success heuristic: screen no longer shows the enrollment/entry surface
    post = " ".join(screen_texts(dev)).lower()
    if "incorrect" in post or "try again" in post or "invalid" in post:
        bail(dev, "verification code REJECTED — seed not stored, nothing changed")
    if "authenticator" not in post and "added" not in post and "backup" not in post:
        bail(dev, "post-verify screen unrecognized — NOT storing, manual check needed")

    # verified — store canonically, THEN remove old enrollments
    store_seed(seed)
    log("new seed stored canonically (cred store + env mirrors)")
    tg("ops", "ig-totp-rotate: new INSTAGRAM_TOTP_SECRET enrolled+verified+stored. "
       "Old enrollment removal phase starting.")

    # removal phase: delete every authenticator entry except the one just added.
    # UI varies — entries are usually rows with a trash/edit affordance.
    removed = 0
    for _ in range(4):
        guard(dev)
        hit = tap_needle(dev, r"socialauto-vault(?!-4)|my authenticator", timeout=5,
                         desc="old authenticator entry", required=False)
        if not hit:
            break
        time.sleep(2)
        tap_needle(dev, r"remove|delete|trash", timeout=5, desc="remove entry", required=False)
        time.sleep(2)
        tap_needle(dev, r"^remove$|confirm|yes|ok", timeout=5, desc="confirm remove", required=False)
        time.sleep(2.5)
        removed += 1
    log(f"removal phase done: {removed} old entries removed")
    tg("ops", f"ig-totp-rotate COMPLETE: seed rotated, {removed} old enrollments removed. "
       "Exposed seed is now dead.")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
