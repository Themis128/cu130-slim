#!/usr/bin/env python3
"""CI/pre-commit guard: every custom celery.schedules subclass MUST define
__reduce__.

PersistentScheduler pickles every schedule entry into the shelve on every
sync; celery's stock schedule.__reduce__ returns
(type(self), (run_every, relative, nowfun)) which does NOT match subclass
ctor signatures -> TypeError on shelve LOAD after restart. Unit tests never
catch this; only a pickle round-trip or this AST scan does.

Usage: schedule_pickle_guard.py <backend_dir>   (dir containing app/worker)
Exit 1 with file:line on violations. Zero deps.
"""
import ast
import sys
from pathlib import Path

# celery.schedules bases that get pickled into the beat shelve
SCHEDULE_BASES = {"schedule", "crontab", "solar", "baseschedule"}


def base_name(node):
    """Last dotted component of a base-class expression, lowercased."""
    if isinstance(node, ast.Name):
        return node.id.lower()
    if isinstance(node, ast.Attribute):
        return node.attr.lower()
    if isinstance(node, ast.Call):  # e.g. class X(crontab(minute=...)) unlikely but safe
        return base_name(node.func)
    return ""


def defines_reduce(cls):
    return any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__reduce__"
        for n in cls.body
    )


def iter_classes(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            yield node


def main():
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("social-automation/backend")
    worker = root / "app" / "worker"
    if not worker.is_dir():
        print(f"error: {worker} not found", file=sys.stderr)
        return 2

    # pass 1: collect every class -> (bases, has_own_reduce)
    classes = {}  # name -> dict
    files = sorted(worker.rglob("*.py"))
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as e:
            print(f"error: {path}: {e}", file=sys.stderr)
            return 2
        for cls in iter_classes(tree):
            classes.setdefault(cls.name, []).append({
                "file": path,
                "line": cls.lineno,
                "bases": {base_name(b) for b in cls.bases},
                "reduce": defines_reduce(cls),
            })

    # pass 2: flag schedule subclasses lacking __reduce__ in their own body
    # or inheritable from another scanned repo class that defines it.
    # fixpoint: a class is safe if it defines __reduce__ or has a base that
    # resolves (by name) to a safe scanned class.
    safe = {name.lower() for name, defs in classes.items() if any(d["reduce"] for d in defs)}
    changed = True
    while changed:
        changed = False
        for name, defs in classes.items():
            if name.lower() in safe:
                continue
            for d in defs:
                if d["bases"] & safe:
                    safe.add(name.lower())
                    changed = True
                    break

    violations = []
    for name, defs in classes.items():
        if name.lower() in safe:
            continue
        for d in defs:
            if d["bases"] & SCHEDULE_BASES:
                violations.append((d["file"], d["line"], name, sorted(d["bases"] & SCHEDULE_BASES)))

    if violations:
        for f, line, name, bases in violations:
            print(f"{f}:{line}: class {name} subclasses {bases} without __reduce__")
        print("\nFix: define __reduce__ returning (cls, (self.run_every,)) or the")
        print("correct ctor args, AND add a pickle round-trip test. See")
        print(".devin/skills/celery-beat-ops/SKILL.md")
        return 1

    n_sched = sum(1 for d in classes.values() for x in d if x["bases"] & SCHEDULE_BASES)
    print(f"OK: {len(files)} files scanned, {n_sched} schedule subclasses, all pickle-safe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
