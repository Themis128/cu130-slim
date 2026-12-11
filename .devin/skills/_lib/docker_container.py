"""Shared helpers for skill scripts."""

import subprocess


def running_containers() -> list[str]:
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:
        return []
    return out.stdout.split()


def resolve_in_names(names: list[str], *candidates: str) -> str | None:
    """Pick the live container name for `candidates` out of `names`.

    Compose recreates can leave hash-prefixed names
    (e.g. ``a73269425e49_social-worker-publishing``), so a hard-coded
    service name goes stale and every exec/inspect/logs false-negatives.
    Prefers an exact match, then a ``<hash>_<candidate>`` suffix match,
    then any name containing the candidate.
    """
    for cand in candidates:
        if cand in names:
            return cand
    for cand in candidates:
        for name in names:
            if name.endswith("_" + cand):
                return name
    for cand in candidates:
        for name in names:
            if cand in name:
                return name
    return None


def resolve_container(*candidates: str) -> str | None:
    """Resolve a live container name against `docker ps`.

    Returns None when Docker is unreachable or nothing matches — callers
    should fall back to the first candidate so error messages stay readable.
    """
    names = running_containers()
    if not names:
        return None
    return resolve_in_names(names, *candidates)
