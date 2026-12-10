#!/usr/bin/env python3
"""Probe Gemini free-tier quota state per model, cheaply.

Free-tier quotas are PER-MODEL (verified 2026-12-10): the gemini-cli default
dies at ~20 req/day while gemini-2.5-flash carries a much larger allowance.
The CI auto-fix lane used to burn runner minutes and spam PR comments with
quota-error noise; this probe checks each candidate model with a 1-token
generateContent call so the workflow can skip silently when everything is
exhausted, and pick the first live model otherwise.

Usage:
  python3 gemini_quota_probe.py            # prints first live model, exit 0
  python3 gemini_quota_probe.py --all      # prints per-model verdicts
Exit 0 = at least one model live, 3 = all quota-dead, 2 = no API key.
"""
import json
import os
import sys
import urllib.request

MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]


def probe(model: str, key: str) -> str:
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={key}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": "hi"}]}],
        "generationConfig": {"maxOutputTokens": 1},
    }).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return "live" if r.status == 200 else f"http-{r.status}"
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return "quota-dead"
        if e.code == 503:
            return "overloaded"
        return f"http-{e.code}"
    except Exception as e:  # noqa: BLE001 — network flaps mean "unknown", not dead
        return f"error:{type(e).__name__}"


def main() -> int:
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        print("no-key")
        return 2
    verdicts = {m: probe(m, key) for m in MODELS}
    if "--all" in sys.argv:
        for m, v in verdicts.items():
            print(f"{m}: {v}")
    for m in MODELS:
        if verdicts[m] == "live":
            print(m if "--all" not in sys.argv else f"first-live: {m}")
            return 0
    print("all-quota-dead" if "--all" not in sys.argv else "first-live: none")
    return 3


if __name__ == "__main__":
    sys.exit(main())
