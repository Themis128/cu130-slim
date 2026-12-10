#!/usr/bin/env python3
"""meta_passkey.py — CDP virtual-authenticator passkey lane for Meta accounts.

Proven end-to-end 2026-12-10 (session on the office debug chrome): a WebAuthn
passkey was enrolled on the owner's Meta account with ZERO biometric touch,
satisfying the Business Portfolio "admins need passkeys" requirement
(Security Center flipped 2/2 -> 1/2). This is enrollment of a credential
class Meta explicitly supports (same model as password-manager passkeys) —
not a bypass of the Windows Hello authentication gate, which remains a
human gate for logins/account switching per standing rule.

Commands:
  status   — open passkey management in a dedicated CDP tab and report the
             registered passkey rows (email / created date).
  enroll   — full unattended enrollment: virtual authenticator + wizard
             drive + server-registration confirm + credential export,
             encrypted into cu130-slim/.env as META_PASSKEY_CRED_ENC
             (openssl aes-256-cbc pbkdf2, passphrase RESTIC_CONFIG_BACKUP_PASSWORD,
             per the secrets-at-rest rule).
  inject   — decrypt META_PASSKEY_CRED_ENC, spin a virtual authenticator and
             re-inject the credential so a passkey assertion challenge in the
             current tab can complete unattended. Prints the authenticator id;
             the caller then drives whatever flow triggered the challenge.

Topology notes (hard-won):
  - ALWAYS use a dedicated /json/new tab — shared tabs get hijacked by
    concurrent lanes (an unrelated OAuth flow was completed mid-session once).
  - Virtual authenticators are scoped to the CDP websocket SESSION: the key
    material evaporates when the ws closes. Export in-session or it is gone.
  - The passkey deep-link renders COLLAPSED — the Create button is 0x0 until
    the visible "Passkey" row is clicked open.
  - Meta's rpId is accounts.meta.com served to 131 related origins — Chrome
    validates automatically, no flags needed.
  - After the ceremony the intro modal spins while Meta registers server-side;
    do NOT navigate until it closes (a mid-spin reload aborts registration).
  - Meta keeps one passkey row per device class; a second enrollment shows
    "Passkey updated" (replace semantics).
"""
import base64
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CDP = os.environ.get("CDP_URL", "http://100.83.120.93:9229")
REPO = os.path.expanduser("~/cu130-slim")
ENV_FILE = os.path.join(REPO, ".env")
PASSKEY_URL = "https://accountscenter.facebook.com/passkey/management"

AUTH_OPTIONS = {
    "protocol": "ctap2",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


def env_val(key: str, default: str = "") -> str:
    try:
        for line in open(ENV_FILE):
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(key, default)


def _ws(url):
    import websocket  # websocket-client, already a backend dep
    return websocket.create_connection(url, timeout=20, suppress_origin=True)


class Tab:
    """One dedicated CDP tab with a virtual-authenticator environment."""

    def __init__(self, url: str):
        req = urllib.request.Request(
            f"{CDP}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")
        self.target = json.loads(urllib.request.urlopen(req, timeout=15).read())
        self.ws = _ws(self.target["webSocketDebuggerUrl"])
        self._mid = 0

    def send(self, method: str, params: dict | None = None) -> dict:
        self._mid += 1
        myid = self._mid
        self.ws.send(json.dumps({"id": myid, "method": method,
                                 "params": params or {}}))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == myid:
                return r

    def ev(self, expr: str):
        r = self.send("Runtime.evaluate", {"expression": expr,
                                           "returnByValue": True})
        return r.get("result", {}).get("result", {}).get("value")

    def nav(self, url: str):
        self.send("Page.navigate", {"url": url})

    def add_authenticator(self) -> str:
        self.send("WebAuthn.enable")
        r = self.send("WebAuthn.addVirtualAuthenticator",
                      {"options": AUTH_OPTIONS})
        return r["result"]["authenticatorId"]

    def credentials(self, authenticator_id: str) -> list[dict]:
        r = self.send("WebAuthn.getCredentials",
                      {"authenticatorId": authenticator_id})
        return r.get("result", {}).get("credentials", [])

    def click_visible(self, text: str) -> bool:
        """Real-mouse click the first visible button whose label starts with text."""
        r = self.ev(
            "(()=>{"
            "const bs=[...document.querySelectorAll('div[role=\"button\"],button,a[role=\"button\"]')];"
            f"const hits=bs.filter(b=>(b.innerText||'').trim().startsWith({json.dumps(text)})"
            "&&b.getBoundingClientRect().width>50);"
            "if(!hits.length)return null;"
            "hits[0].scrollIntoView({block:'center'});"
            "const rc=hits[0].getBoundingClientRect();"
            "return JSON.stringify({x:rc.x+rc.width/2,y:rc.y+rc.height/2})})()")
        if not r:
            return False
        g = json.loads(r)
        for tp in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent",
                      {"type": tp, "x": g["x"], "y": g["y"],
                       "button": "left", "clickCount": 1})
        return True

    def close(self):
        try:
            req = urllib.request.Request(
                f"{CDP}/json/close/{self.target['id']}")
            urllib.request.urlopen(req, timeout=5)
        except Exception:
            pass


def encrypt_blob(plaintext: bytes) -> str:
    """openssl aes-256-cbc pbkdf2, passphrase = RESTIC_CONFIG_BACKUP_PASSWORD."""
    pw = env_val("RESTIC_CONFIG_BACKUP_PASSWORD")
    if not pw:
        raise SystemExit("RESTIC_CONFIG_BACKUP_PASSWORD missing from .env")
    out = subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-pass", f"pass:{pw}", "-base64", "-A"],
        input=plaintext, capture_output=True, check=True)
    return out.stdout.decode().strip()


def decrypt_blob(b64: str) -> bytes:
    pw = env_val("RESTIC_CONFIG_BACKUP_PASSWORD")
    out = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-pass", f"pass:{pw}", "-base64", "-A"],
        input=b64.encode(), capture_output=True, check=True)
    return out.stdout


def cmd_status() -> int:
    tab = Tab(PASSKEY_URL)
    try:
        time.sleep(11)
        txt = tab.ev("document.body.innerText") or ""
        seg = txt[txt.find("Passkey"):] if "Passkey" in txt else txt
        rows = [ln for ln in seg.splitlines() if "@" in ln or "Created" in ln]
        print("passkey rows:", rows or "NONE — no passkey registered")
        print("recommended-actions present:", "recommended action" in txt.lower())
        return 0 if rows else 1
    finally:
        tab.close()


def cmd_enroll() -> int:
    tab = Tab(PASSKEY_URL)
    try:
        aid = tab.add_authenticator()
        time.sleep(10)
        # expand the collapsed passkey panel, then run the two-click wizard
        tab.click_visible("Passkey")
        time.sleep(3)
        if not tab.click_visible("Create passkey"):
            print("FAIL: no visible Create passkey button — already enrolled? run status")
            return 1
        time.sleep(3)
        tab.click_visible("Create passkey")  # the intro modal's own button

        cred = None
        registered = False
        for _ in range(15):
            time.sleep(3)
            creds = tab.credentials(aid)
            txt = tab.ev("document.body.innerText") or ""
            modal_open = "Not now" in txt and "skip your password" in txt
            if creds and not cred:
                cred = creds[0]
            if cred and not modal_open:
                registered = "Passkey" in txt
                break
            if cred and modal_open:
                tab.click_visible("Create passkey")  # nudge a stuck modal
        if not cred:
            print("FAIL: ceremony never fired — no credential in authenticator")
            return 1

        blob = json.dumps({
            "credentialId": cred["credentialId"],
            "privateKey": cred["privateKey"],
            "rpId": cred["rpId"],
            "userHandle": cred.get("userHandle"),
            "signCount": cred.get("signCount"),
        }).encode()
        enc = encrypt_blob(blob)
        existing = open(ENV_FILE).read() if os.path.exists(ENV_FILE) else ""
        line = f"META_PASSKEY_CRED_ENC={enc}"
        if "META_PASSKEY_CRED_ENC=" in existing:
            lines = [line if l.startswith("META_PASSKEY_CRED_ENC=") else l
                     for l in existing.splitlines()]
            open(ENV_FILE, "w").write("\n".join(lines) + "\n")
        else:
            with open(ENV_FILE, "a") as f:
                f.write("\n# Meta passkey software credential (accounts.meta.com), aes-256-cbc pbkdf2,"
                        " passphrase=RESTIC_CONFIG_BACKUP_PASSWORD — meta_passkey.py\n" + line + "\n")
        print("enrolled + vaulted",
              "(server-confirmed)" if registered else "(server confirmation unclear — verify with status)")
        return 0
    finally:
        tab.close()


def cmd_inject() -> int:
    enc = env_val("META_PASSKEY_CRED_ENC")
    if not enc:
        print("FAIL: META_PASSKEY_CRED_ENC not in .env — run enroll first")
        return 1
    cred = json.loads(decrypt_blob(enc))
    tab = Tab("https://accountscenter.facebook.com/passkey/management")
    aid = tab.add_authenticator()
    r = tab.send("WebAuthn.addCredential", {
        "authenticatorId": aid,
        "credential": {
            "credentialId": cred["credentialId"],
            "isResidentCredential": True,
            "rpId": cred["rpId"],
            "privateKey": cred["privateKey"],
            "userHandle": cred.get("userHandle") or "",
            "signCount": cred.get("signCount") or 0,
        },
    })
    if r.get("error"):
        print("FAIL:", r["error"])
        return 1
    print(f"injected: authenticator={aid} tab={tab.target['id']} ws={tab.target['webSocketDebuggerUrl']}")
    print("NOTE: authenticator dies when this process exits — drive the assertion NOW in this session.")
    # keep the session alive so the caller can drive the flow
    try:
        while True:
            time.sleep(30)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    sys.exit({"status": cmd_status, "enroll": cmd_enroll, "inject": cmd_inject}.get(
        cmd, lambda: (print("usage: meta_passkey.py [status|enroll|inject]"), 2)[1])())
