#!/usr/bin/env python3
"""memory-secret-scan — detect plaintext secrets in agent memory files.

User directive 2026-12-06: backup codes, 2FA recovery material, TOTP seeds and
similar one-time secrets are NEVER plaintext in memory files, serena memories,
repos, docs or notes. TruffleHog --only-verified cannot catch these (a TOTP
seed or backup code has no external API to verify against), so this scanner
uses high-signal regex patterns instead.

Usage:
    memory-secret-scan.py [paths...]     scan paths (default: every ~/repo/.serena)
    memory-secret-scan.py --staged       scan staged content (pre-commit/pre-push)
    echo content | memory-secret-scan.py -   scan stdin

Exit 0 = clean, 1 = findings. Inline suppression: trailing `scan-ok` on the line.
"""
import re
import subprocess
import sys
from pathlib import Path

HOME = Path.home()

PATTERNS = [
    # Base32 TOTP seeds: 16/32/48/64 chars from A-Z2-7, must contain at least
    # one digit 2-7 and one letter (pure uppercase words can't match).
    ("base32-totp-seed", re.compile(r"\b(?=[A-Z2-7]*[2-7])(?=[A-Z2-7]*[A-Z])[A-Z2-7]{16}(?:[A-Z2-7]{16}){0,3}\b")),
    # Hex secrets (32-64 chars, mixed) — ONLY flagged in secret-ish context;
    # bare 32-hex strings are usually CF zone/account/tunnel IDs or git SHAs.
    ("hex-secret", re.compile(r"(?i)(?:secret|token|password|passphrase|api[_ -]?key|seed)\S*\s*[=:(]\s*[\"']?(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{32,64}\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY")),
    # Backup-code JSON arrays: ["12345678","87654321",...] (3+ codes)
    ("backup-code-array", re.compile(r'\[\s*"\d{8}"(?:\s*,\s*"\d{8}"){2,}\s*\]')),
    # TOTP seed assigned inline: TOTP_SECRET (= ABCD..., seed: ABCD...
    ("inline-seed-assignment", re.compile(r"(?i)(?:totp[_ -]?secret|seed|backup[_ -]?codes?)\s*[=:(]\s*[\"']?[A-Z2-7]{16,64}")),
]

ALLOW_MARK = "scan-ok"
PLACEHOLDER_RE = re.compile(r"(?i)(redacted|<[^>]+>|x{4,}|\*{4,}|encrypted)")


def false_positive(line: str) -> bool:
    return ALLOW_MARK in line or bool(PLACEHOLDER_RE.search(line))


def scan_text(text: str, label: str):
    findings = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, rx in PATTERNS:
            if rx.search(line) and not false_positive(line):
                findings.append((label, lineno, name, line.strip()[:100]))
    return findings


def scan_file(path: Path):
    try:
        return scan_text(path.read_text(encoding="utf-8", errors="replace"), str(path))
    except OSError:
        return []


def main(argv):
    paths = argv[1:]
    findings = []
    if paths == ["-"]:
        findings = scan_text(sys.stdin.read(), "<stdin>")
    elif paths == ["--staged"]:
        files = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True,
        ).stdout.split()
        for f in files:
            if ".serena" not in f:
                continue
            blob = subprocess.run(["git", "show", f":{f}"], capture_output=True, text=True).stdout
            findings += scan_text(blob, f + " (staged)")
    elif paths:
        for p in paths:
            pp = Path(p)
            if pp.is_dir():
                for f in sorted(pp.rglob("*.md")):
                    findings += scan_file(f)
            else:
                findings += scan_file(pp)
    else:
        for repo in sorted(HOME.iterdir()):
            if (repo / ".git").exists():
                base = repo / ".serena" / "memories"
                if base.is_dir():
                    for f in sorted(base.rglob("*.md")):
                        findings += scan_file(f)

    for label, lineno, name, snippet in findings:
        print(f"PLAINTEXT-SECRET {name}  {label}:{lineno}  {snippet}")
    if findings:
        print(f"\n{len(findings)} finding(s) — encrypt or redact before committing "
              "(directive 2026-12-06). Suppress false positives with a trailing 'scan-ok'.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
