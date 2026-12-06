#!/usr/bin/env python3
"""Mint the token-gated approve/reject link for an agency proposal draft.

The HMAC token needs JWT_SECRET_KEY, which lives inside the social-api
container — this script runs the token mint there and prints the public URL.

Usage: proposal_link.py <proposal-uuid> [--check]
  --check  also GET the link locally and report the HTTP status
"""

import subprocess
import sys

MINT = (
    "import sys, uuid;"
    "sys.path.insert(0, '/app');"
    "from app.services.agency_pipeline import proposal_action_url;"
    "print(proposal_action_url(uuid.UUID(sys.argv[1])))"
)


def mint(proposal_id: str) -> str:
    r = subprocess.run(
        ["docker", "exec", "-w", "/app", "social-api", "python", "-c", MINT, proposal_id],
        capture_output=True,
        text=True,
        timeout=60,
    )
    url = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if r.returncode != 0 or not url.startswith("http"):
        sys.exit(f"mint failed: {r.stderr.strip() or r.stdout.strip()}")
    return url


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    url = mint(args[0])
    print(url)
    if "--check" in sys.argv:
        import urllib.request

        try:
            code = urllib.request.urlopen(url.replace("social.cloudless.gr", "localhost:8083"), timeout=15).status
        except Exception as e:  # noqa: BLE001 — report, don't crash
            code = f"ERR {e}"
        print(f"local check: {code}")


if __name__ == "__main__":
    main()
