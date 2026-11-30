#!/usr/bin/env python3
"""cf_billing_watch — hard-guarantee guard for the <=EUR5/mo Cloudflare budget.

Runs weekly via cron. Two checks, both read-only:

1. Subscription drift — lists /accounts/{acc}/subscriptions and flags any
   rate plan that is ACTIVE (not cancel_at_period_end) and outside the
   approved allowlist. Approved active set:
     teams_free, workers_paid ($5 base), r2_paid (datalake),
     beta_analytics_engine_api (cloudless_analytics dataset in prod use)
   Everything else must be cancelled-at-period-end or absent.

2. Invoice overage — reads /accounts/{acc}/billing/history and flags:
   - any invoice with status OPEN and amount_to_pay > 0 (unpaid debt)
   - the latest CLOSED invoice whose `amount` exceeds BUDGET_USD
     (Workers Paid base $5 + usage headroom; ~EUR5.40 at ~1.08 USD/EUR)

Alerts via tg_alert.py #ops on drift; prints a JSON status line either way.

Usage: cf_billing_watch.py [--json] [--alert]
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

API = "https://api.cloudflare.com/client/v4"
ACC = "fb7dc7b69b662480cd5961a4d1913c78"
ENV_FILE = Path.home() / "cu130-slim" / ".env"
TG_ALERT = Path.home() / "cu130-slim" / ".devin" / "skills" / "telegram-alert-ops" / "scripts" / "tg_alert.py"

# Active (non-cancelled) rate plans that are approved to bill.
ALLOWED_ACTIVE = {"teams_free", "workers_paid", "r2_paid", "beta_analytics_engine_api"}
# Latest CLOSED invoice amount (USD) above which we alert. $5 Workers Paid
# base + ~$0.75 usage headroom ~= EUR5.40.
BUDGET_USD = 5.75
# Only evaluate invoices issued on/after the 2026-11-30 PAYGO cancellations
# (observability/images/log-explorer). Older invoices reflect the old spend.
INVOICE_BASELINE = "2026-11-30"


def _env(name: str) -> str:
    v = __import__("os").environ.get(name)
    if v:
        return v
    try:
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _api(path: str) -> dict:
    tok = _env("CLOUDFLARE_BILLING_TOKEN") or _env("CLOUDFLARE_API_TOKEN")
    req = urllib.request.Request(
        f"{API}{path}", headers={"Authorization": f"Bearer {tok}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"success": False, "errors": [{"message": str(e)}]}


def check_subscriptions() -> list[str]:
    d = _api(f"/accounts/{ACC}/subscriptions")
    if not d.get("success"):
        return [f"subscriptions API error: {d.get('errors')}"]
    drift = []
    for s in d.get("result") or []:
        plan = (s.get("rate_plan") or {}).get("id") or s.get("name") or "?"
        if s.get("cancel_at_period_end"):
            continue
        if plan not in ALLOWED_ACTIVE:
            drift.append(f"UNAPPROVED ACTIVE SUBSCRIPTION: {plan} ({s.get('id')})")
    return drift


def check_invoices() -> list[str]:
    d = _api(f"/accounts/{ACC}/billing/history?per_page=10")
    if not d.get("success"):
        return [f"billing/history API error: {d.get('errors')}"]
    all_rows = [r for r in (d.get("result") or []) if r.get("type") == "invoice"]
    drift = []
    for r in all_rows:
        if r.get("status") == "OPEN" and (r.get("amount_to_pay") or 0) > 0:
            drift.append(
                f"UNPAID INVOICE {r.get('receipt_id')}: {r.get('currency')} "
                f"{r.get('amount_to_pay')} due ({r.get('occurred_at')})"
            )
    rows = [r for r in all_rows if (r.get("occurred_at") or "") >= INVOICE_BASELINE]
    closed = [r for r in rows if r.get("status") == "CLOSED" and r.get("amount")]
    if closed:
        latest = max(closed, key=lambda r: r.get("occurred_at", ""))
        amt = latest.get("amount") or 0
        if amt > BUDGET_USD:
            drift.append(
                f"LATEST INVOICE OVER BUDGET: {latest.get('receipt_id')} "
                f"${amt:.2f} on {latest.get('occurred_at')} "
                f"(budget ${BUDGET_USD:.2f} ~= EUR5)"
            )
    return drift


def alert(text: str) -> None:
    if not TG_ALERT.exists():
        return
    try:
        subprocess.run(
            [sys.executable, str(TG_ALERT), "ops", text],
            timeout=30, capture_output=True,
        )
    except Exception:
        pass


def main() -> int:
    drift = check_subscriptions() + check_invoices()
    status = {
        "ok": not drift,
        "drift": drift,
        "budget_usd": BUDGET_USD,
        "allowed_active": sorted(ALLOWED_ACTIVE),
    }
    if "--json" in sys.argv:
        print(json.dumps(status, indent=2))
    else:
        print(("OK" if status["ok"] else "DRIFT"), json.dumps(drift))
    if drift and "--alert" in sys.argv:
        alert("cf-billing drift: " + " | ".join(drift))
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
