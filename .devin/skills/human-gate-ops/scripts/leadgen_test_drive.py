#!/usr/bin/env python3
"""leadgen_test_drive.py — exercise the leads_retrieval webhook path.

Meta App Review's leads_retrieval draft needs fresh evidence that the app
reads leads. The Graph API provides a test-lead edge:
    POST /{form_id}/test_leads   (page token, advertiser role, 1/form max)
    GET  /{form_id}/test_leads   (list)
    DELETE /{lead_id}            (remove the test lead — owner-only)
Creating one fires the real leadgen webhook → SocialAuto's webhook handler
→ EspoCRM, end-to-end, no ad spend.

  leadgen_test_drive.py status   # forms + existing test leads + webhook sub
  leadgen_test_drive.py fire     # create a test lead on the first form
  leadgen_test_drive.py verify   # check the lead surfaced (webhook/API)
  leadgen_test_drive.py clean    # delete the test lead

Secrets via SecretStore in social-api (page token for cloudless.gr Page
116436681562585). Research: developers.facebook.com lead-ads testing doc +
facebook-python-business-sdk leadgenform.create_test_lead.
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV_FILE = Path.home() / "cu130-slim" / ".env"
if ENV_FILE.exists():
    for _l in ENV_FILE.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _, _v = _l.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

GRAPH = "https://graph.facebook.com/v21.0"
PAGE_ID = "116436681562585"  # cloudless.gr Page


def _secret(key):
    code = ("import asyncio, base64\n"
            "from app.services.secret_store import SecretStore\n"
            "async def m():\n"
            f"    v = await SecretStore().get('{key}')\n"
            "    print('SECRET::' + base64.b64encode((v or '').encode()).decode())\n"
            "asyncio.run(m())")
    r = subprocess.run(["docker", "exec", "social-api", "python3", "-c", code],
                       capture_output=True, text=True, timeout=60)
    for l in r.stdout.splitlines():
        if l.startswith("SECRET::"):
            v = base64.b64decode(l[8:].strip()).decode()
            return v or None
    return None


def _page_token():
    """Page access token for the cloudless.gr Page — the facebook
    social_accounts row's decrypted token (flat secret keys are stale)."""
    code = ("import asyncio, base64\n"
            "from sqlalchemy import select\n"
            "from app.db.session import async_session_maker as AsyncSessionLocal\n"
            "from app.models.social_account import SocialAccount\n"
            "from app.core.security import decrypt_token\n"
            "async def m():\n"
            "    async with AsyncSessionLocal() as s:\n"
            "        rows = (await s.execute(select(SocialAccount).where(\n"
            "            SocialAccount.platform == 'facebook'))).scalars().all()\n"
            "        for r in rows:\n"
            "            if r.access_token_enc:\n"
            "                try:\n"
            "                    t = decrypt_token(r.access_token_enc)\n"
            "                    print('TOKEN::' + base64.b64encode(t.encode()).decode()\n"
            "                          + '::' + (r.username or r.display_name or ''))\n"
            "                except Exception: pass\n"
            "asyncio.run(m())")
    r = subprocess.run(["docker", "exec", "social-api", "python3", "-c", code],
                       capture_output=True, text=True, timeout=60)
    for l in r.stdout.splitlines():
        if l.startswith("TOKEN::"):
            tok, _, who = l[7:].partition("::")
            if "cloudless" in who.lower():
                return base64.b64decode(tok).decode()
            cand = base64.b64decode(tok).decode()
    # fallback: first facebook row token
    return cand if 'cand' in dir() else None


def _graph(method, path, token, fields=None):
    url = f"{GRAPH}/{path}"
    data = None
    if fields:
        data = urllib.parse.urlencode(
            {k: json.dumps(v) if isinstance(v, (list, dict)) else v
             for k, v in {**fields, "access_token": token}.items()}).encode()
    else:
        sep = "&" if "?" in url else "?"
        url += f"{sep}access_token={token}"
    req = urllib.request.Request(url, data=data, method=method)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        return {"error": json.loads(e.read() or b"{}").get("error", {}),
                "_http": e.code}
    except Exception as e:
        return {"_err": str(e)}


def _forms(token):
    r = _graph("GET", f"{PAGE_ID}/leadgen_forms?fields=id,name,status", token)
    return r.get("data", []), r


def status():
    tok = _page_token()
    if not tok:
        return {"status": "no_token"}
    forms, raw = _forms(tok)
    subs = _graph("GET", f"{PAGE_ID}/subscribed_apps", tok)
    return {"forms": [{"id": f["id"], "name": f.get("name"),
                       "status": f.get("status")} for f in forms],
            "subscribed_apps": subs, "raw_err": raw.get("error")}


def fire():
    tok = _page_token()
    if not tok:
        return {"status": "no_token"}
    forms, _ = _forms(tok)
    if not forms:
        return {"status": "no_forms",
                "how": "create a leadgen form on the Page first (Meta console)"}
    f = forms[0]
    r = _graph("POST", f"{f['id']}/test_leads", tok,
               {"field_data": [
                   {"name": "full_name", "values": ["Cloudless Test Lead"]},
                   {"name": "email", "values": ["test-lead@cloudless.gr"]}]})
    if "id" in r:
        return {"status": "fired", "form": f["id"], "lead_id": r["id"],
                "note": "webhook RTU should hit social.cloudless.gr within seconds"}
    return {"status": "failed", "form": f["id"], "error": r}


def verify():
    tok = _page_token()
    if not tok:
        return {"status": "no_token"}
    forms, _ = _forms(tok)
    out = []
    for f in forms:
        r = _graph("GET", f"{f['id']}/test_leads", tok)
        out.append({"form": f["id"], "test_leads": r.get("data", r)})
    return {"status": "ok", "forms": out}


def clean():
    tok = _page_token()
    v = verify()
    deleted = []
    for f in v.get("forms", []):
        for lead in f.get("test_leads", []):
            lid = lead.get("id")
            if lid:
                r = _graph("DELETE", lid, tok)
                deleted.append({"lead": lid, "result": r})
    return {"status": "cleaned", "deleted": deleted}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    print(json.dumps({"status": status, "fire": fire, "verify": verify,
                      "clean": clean}[cmd](), indent=1, default=str))
