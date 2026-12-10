#!/usr/bin/env python3
"""schedule_pickle_guard.py — enforce __reduce__ on custom celery schedules.

celery's PersistentScheduler pickles every beat_schedule entry into the
shelve on every sync. Stock `celery.schedules.schedule.__reduce__`
returns `(type(self), (self.run_every, self.relative, self.nowfun))`,
which does NOT match subclass constructor signatures — any custom
schedule subclass without its own `__reduce__` crash-loops celery-beat
on the next shelve load (2026-12-10 outage).

AST scan, zero deps. Exit 1 on violations.

Usage: schedule_pickle_guard.py [backend_dir]   (default: repo backend)
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

# Base classes whose subclasses MUST define __reduce__ (or inherit one
# from a repo class that does). crontab/schedule are celery builtins —
# we only flag classes DEFINED in this repo.
SCHEDULE_BASES = {"schedule", "crontab", "BaseSchedule", "BaseSchedule"}


def _base_names(bases: list[ast.expr]) -> set[str]:
    names = set()
    for b in bases:
        if isinstance(b, ast.Name):
            names.add(b.id)
        elif isinstance(b, ast.Attribute):
            names.add(b.attr)
        elif isinstance(b, ast.Subscript):
            names.update(_base_names([b.value]))
    return names


def _defines_reduce(node: ast.ClassDef) -> bool:
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and item.name == "__reduce__":
            return True
    return False


def scan_file(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError as e:
        return [f"{path}:{e.lineno}: syntax error: {e.msg}"]

    # classes that define __reduce__ themselves (local good ancestors)
    good = {n.name for n in ast.walk(tree)
            if isinstance(n, ast.ClassDef) and _defines_reduce(n)}

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = _base_names(node.bases)
        if not (bases & SCHEDULE_BASES):
            continue
        if _defines_reduce(node):
            continue
        # inherits a working __reduce__ from a repo class that defines one
        if bases <= good or (bases & good and not (bases & SCHEDULE_BASES)):
            continue
        violations.append(
            f"{path}:{node.lineno}: class {node.name} subclasses "
            f"{sorted(bases & SCHEDULE_BASES)} without __reduce__ — "
            "PersistentScheduler shelve pickling will crash celery-beat"
        )
    return violations


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else \
        Path(__file__).resolve().parents[4] / "social-automation" / "backend"
    worker = root / "app" / "worker"
    if not worker.is_dir():
        print(f"FAIL: {worker} not found", file=sys.stderr)
        return 2
    violations: list[str] = []
    files = sorted(worker.rglob("*.py"))
    for f in files:
        violations.extend(scan_file(f))
    if violations:
        for v in violations:
            print(f"VIOLATION {v}")
        print(f"\n{len(violations)} schedule class(es) missing __reduce__ "
              "across {len(files)} files")
        return 1
    print(f"OK: {len(files)} worker files scanned, all custom schedule "
          "classes define __reduce__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
