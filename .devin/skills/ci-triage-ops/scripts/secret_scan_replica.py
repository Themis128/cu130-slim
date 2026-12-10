#!/usr/bin/env python3
"""secret_scan_replica.py — reproduce the secret-scan CI trufflehog run locally.

The `secret-scan` workflow's TruffleHog action executes, for pull_request
events:

    docker run --rm -v .:/tmp -w /tmp ghcr.io/trufflesecurity/trufflehog:latest \
        git file:///tmp/ --since-commit <pull_request.base.sha> \
        --branch <github.sha> --fail --no-update --github-actions \
        --only-verified --exclude-paths=.github/trufflehog-exclude.txt

For pull_request events `github.sha` is the ephemeral merge commit
(`refs/pull/N/merge`). Its FIRST parent is the base tip the workflow saw
and the merge commit itself is what `--branch` scanned — resolving the
merge ref reproduces the exact CI range.

Use this BEFORE assuming a secret-scan failure is a real credential:
self-hosted cu130-slim runners share this host's Docker Desktop engine,
which flaps (container `unexpected EOF`, engine hangs) often enough to
fail the step outright — seen on #3353 and #3358 (2026-12-10), both green
on `gh run rerun --failed` with zero local findings.

Output is whitelisted to detector name + verified flag + file/commit.
Raw/RawV2 secret values are NEVER printed — do not add them.

Usage:
    secret_scan_replica.py --pr 3353
    secret_scan_replica.py --base <sha> --head <sha>
    secret_scan_replica.py --pr 3353 --only-verified   # match CI exactly
    secret_scan_replica.py --pr 3353 --image ghcr.io/trufflesecurity/trufflehog:3.97.1
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

DEFAULT_IMAGE = "ghcr.io/trufflesecurity/trufflehog:latest"
DEFAULT_TIMEOUT = 900


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def repo_root() -> str:
    out = run(["git", "rev-parse", "--show-toplevel"])
    if out.returncode != 0:
        sys.exit("not inside a git repository")
    return out.stdout.strip()


def resolve_pr_range(repo: str, pr: int) -> tuple[str, str]:
    """Return (base_sha, head_sha) exactly as CI saw them for a PR."""
    run(["git", "-C", repo, "fetch", "-q", "origin",
         f"+refs/pull/{pr}/merge:refs/remotes/pr{pr}-merge",
         f"+refs/pull/{pr}/head:refs/remotes/pr{pr}-head"])
    merge_sha = run(["git", "-C", repo, "rev-parse", f"refs/remotes/pr{pr}-merge"])
    if merge_sha.returncode != 0 or not merge_sha.stdout.strip():
        sys.exit(f"could not resolve merge ref for PR #{pr} (merged+deleted ref?)")
    merge_commit = merge_sha.stdout.strip()
    base = run(["git", "-C", repo, "rev-parse", f"{merge_commit}^1"])
    if base.returncode != 0:
        sys.exit(f"merge commit {merge_commit[:9]} has no first parent")
    return base.stdout.strip(), merge_commit


def ensure_objects(repo: str, *shas: str) -> None:
    for sha in shas:
        if run(["git", "-C", repo, "cat-file", "-e", sha]).returncode != 0:
            run(["git", "-C", repo, "fetch", "-q", "origin", sha])


def docker_cmd(repo: str, image: str, base: str, head: str,
               only_verified: bool, extra: list[str]) -> list[str]:
    cmd = [
        "docker", "run", "--rm",
        "-v", f"{repo}:/repo",
        image,
        "git", "file:///repo",
        "--since-commit", base,
        "--branch", head,
        "--json", "--no-update",
    ]
    if only_verified:
        cmd.append("--only-verified")
    exclude = os.path.join(repo, ".github", "trufflehog-exclude.txt")
    if os.path.exists(exclude):
        cmd += ["--exclude-paths", ".github/trufflehog-exclude.txt"]
    cmd += extra
    return cmd


def safe_finding(obj: dict) -> dict:
    """Whitelist-only projection — never emit Raw/RawV2/secret material."""
    git_meta = (obj.get("SourceMetadata") or {}).get("Data", {}).get("Git", {})
    out = {
        "detector": obj.get("DetectorName"),
        "decoder": obj.get("DecoderName"),
        "verified": bool(obj.get("Verified")),
        "commit": git_meta.get("commit"),
        "file": git_meta.get("file"),
    }
    if git_meta.get("line") is not None:
        out["line"] = git_meta["line"]
    return {k: v for k, v in out.items() if v not in (None, "")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pr", type=int, help="PR number — resolves merge ref like CI")
    src.add_argument("--base", help="base SHA (push-event style)")
    ap.add_argument("--head", help="head/branch SHA (required with --base)")
    ap.add_argument("--repo", default=None, help="repo path (default: cwd toplevel)")
    ap.add_argument("--image", default=DEFAULT_IMAGE)
    ap.add_argument("--only-verified", action="store_true",
                    help="match CI's --only-verified (default: show all candidates)")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--extra-args", nargs="*", default=[],
                    help="extra trufflehog args appended verbatim")
    args = ap.parse_args()

    repo = os.path.abspath(args.repo or repo_root())
    if not os.path.isdir(os.path.join(repo, ".git")):
        sys.exit(f"{repo}/.git is not a directory — worktrees can't be scanned "
                 f"directly (their .git is a pointer file). Pass --repo <main checkout>.")

    if args.pr:
        base, head = resolve_pr_range(repo, args.pr)
    else:
        if not args.head:
            sys.exit("--head required with --base")
        base, head = args.base, args.head
    ensure_objects(repo, base, head)

    cmd = docker_cmd(repo, args.image, base, head, args.only_verified, args.extra_args)
    print(f"# range {base[:9]}..{head[:9]}  image={args.image}", file=sys.stderr)
    print(f"# {' '.join(cmd)}", file=sys.stderr)

    try:
        proc = run(cmd, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        print("trufflehog timed out — likely infra; retry or rerun the CI job", file=sys.stderr)
        return 2
    if proc.returncode not in (0, 1):  # trufflehog exits 183/1 on findings, >1 on error
        tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
        print(f"trufflehog errored (exit {proc.returncode}):\n{tail}", file=sys.stderr)
        return 2

    findings = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            findings.append(safe_finding(json.loads(line)))
        except json.JSONDecodeError:
            continue

    verified = [f for f in findings if f.get("verified")]
    for f in findings:
        print(json.dumps(f))
    print(f"# {len(findings)} candidate(s), {len(verified)} verified", file=sys.stderr)

    if not findings:
        print("VERDICT: clean — CI failure was infra flake; `gh run rerun --failed` is safe",
              file=sys.stderr)
        return 0
    if verified:
        print("VERDICT: VERIFIED secret(s) present — fix content, then rotate the credential",
              file=sys.stderr)
        return 1
    print("VERDICT: unverified candidates only — CI (--only-verified) should pass; "
          "failure was likely flake", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
