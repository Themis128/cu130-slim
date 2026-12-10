#!/usr/bin/env python3
"""meta_bm_probe.py — Business Manager inventory probe (read-only).

Answers the "meta-coadmin" gate question programmatically: who has which
role on the cloudless.gr portfolio, whether the portfolio is verified,
what apps/ad accounts/WABAs/system users exist — via the Graph API
business_management edge.

Token resolution order:
  1. --token <value> or META_BM_TOKEN env
  2. WHATSAPP_ACCESS_TOKEN / META_ACCESS_TOKEN from env or ~/cu130-slim/.env
     (the WABA user token carries business_management and is the longest-
     lived Meta user token in the estate — verified valid 2026-12-10)

Usage:
  meta_bm_probe.py                 # full inventory of default BM
  meta_bm_probe.py --biz <id>      # different portfolio
  meta_bm_probe.py --json          # machine-readable

Never prints tokens.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://graph.facebook.com/v21.0"
DEFAULT_BIZ = "1558125105019725"
ENV_PATH = os.path.expanduser("~/cu130-slim/.env")


def _env_key(key):
    v = os.environ.get(key)
    if v:
        return v
    try:
        for line in open(ENV_PATH):
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _token(cli):
    return (cli or _env_key("META_BM_TOKEN")
            or _env_key("WHATSAPP_ACCESS_TOKEN")
            or _env_key("META_ACCESS_TOKEN"))


def _get(path, params, token):
    q = urllib.parse.urlencode({**params, "access_token": token})
    req = urllib.request.Request(f"{API}/{path}?{q}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return {"_error": json.load(e).get("error", {}).get("message", str(e))}
        except Exception:
            return {"_error": f"HTTP {e.code}"}
    except Exception as e:
        return {"_error": str(e)[:160]}


def _edge(tok, biz, edge, fields=""):
    p = {"limit": 50}
    if fields:
        p["fields"] = fields
    return _get(f"{biz}/{edge}", p, tok)


def probe(biz, token):
    out = {"business_id": biz}
    info = _get(biz, {"fields": "name,verification_status,created_time"}, token)
    out["business"] = info
    out["business_users"] = _edge(token, biz, "business_users")
    out["pending_users"] = _edge(token, biz, "pending_users")
    out["system_users"] = _edge(token, biz, "system_users")
    out["owned_apps"] = _edge(token, biz, "owned_apps", "id,name,category")
    out["adaccounts"] = _edge(
        token, biz, "owned_ad_accounts",
        "id,name,account_status,amount_spent")
    out["client_adaccounts"] = _edge(
        token, biz, "client_ad_accounts", "id,name,account_status")
    out["whatsapp_business_accounts"] = _edge(
        token, biz, "owned_whatsapp_business_accounts", "id,name")
    # Pages owned by the business (page access context)
    out["owned_pages"] = _edge(token, biz, "owned_pages", "id,name")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--biz", default=DEFAULT_BIZ)
    ap.add_argument("--token", default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    tok = _token(a.token)
    if not tok:
        print("no usable Meta token (WHATSAPP_ACCESS_TOKEN / META_ACCESS_TOKEN / --token)",
              file=sys.stderr)
        return 1
    res = probe(a.biz, tok)
    if a.json:
        print(json.dumps(res, indent=1))
        return 0
    b = res.get("business", {})
    print(f"BM {res['business_id']}: {b.get('name','?')} "
          f"verification={b.get('verification_status','?')}")
    for row in res["business_users"].get("data", []):
        print(f"  user {row.get('id')} '{row.get('name','')}' role={row.get('role')}")
    for label, key in (("pending", "pending_users"), ("system_users", "system_users"),
                       ("apps", "owned_apps"), ("adaccounts", "adaccounts"),
                       ("client_adaccounts", "client_adaccounts"),
                       ("wabas", "whatsapp_business_accounts"),
                       ("pages", "owned_pages")):
        d = res[key].get("data", [])
        err = res[key].get("_error")
        print(f"  {label}: {len(d)}" + (f" (err: {err[:80]})" if err else ""))
        for row in d[:10]:
            print(f"    - {row.get('id')} {row.get('name','')} {row.get('role','')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
