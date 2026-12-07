#!/usr/bin/env python3
"""Regenerate a conflicted PR's pnpm lockfile in a k8s Job and push it.

  lockfile_regen_k8s.py <PR#> [<PR#>...] [--repo owner/name] [--ns socialauto-ops]
                        [--base main] [--dry-run] [--no-push] [--timeout 600]

For DIRTY PRs whose diff is only manifests + pnpm-lock.yaml (dependabot
batches on a shared workspace lockfile), spawning a Job to re-resolve the
lockfile against the current base is the semantic "@dependabot recreate" —
no force-push, no rebuild PR, the head branch keeps its history and
auto-merge. The Job fetches codeload tarballs (public repos need no auth;
GH_TOKEN is forwarded when present), overlays the PR's manifest changes onto
the base tree, runs `pnpm install --lockfile-only`, and emits the gzipped
lockfile through pod logs (folded base64, CRI-safe 4k lines).

Exit codes: 0 all handled | 3 every PR skipped as non-lockfile surface
(caller should fall back to pr_rebuild.py) | 1 one or more PRs failed.
"""
import argparse
import base64
import gzip
import json
import os
import re
import subprocess
import sys
import time

NS = "socialauto-ops"
IMAGE = "node:24-alpine"
MANIFEST_RE = re.compile(r"(^|/)(package\.json|pnpm-workspace\.yaml|\.npmrc)$")
LOCK_RE = re.compile(r"(^|/)pnpm-lock\.yaml$")

POD_SH = r"""
set -u
mkdir -p /work
cd /work
corepack enable 2>/dev/null || corepack prepare pnpm@9 --activate || true
dl() {
  if [ -n "${GH_TOKEN:-}" ]; then wget -q -O "$2" --header="Authorization: Bearer $GH_TOKEN" "$1";
  else wget -q -O "$2" "$1"; fi
}
dl "https://codeload.github.com/$REPO/tar.gz/$BASE_SHA" /tmp/base.tgz || { echo "RESULT all FAIL base-fetch"; echo REGEN_DONE; exit 1; }
mkdir -p /work/base && tar xzf /tmp/base.tgz -C /work/base --strip-components=1
printf '%s\n' "$PRS" | while IFS='|' read -r num sha lock manifs; do
  [ -z "$num" ] && continue
  d="/work/r$num"
  rm -rf "$d"; mkdir -p "$d"; cp -a /work/base/. "$d/"
  if ! dl "https://codeload.github.com/$REPO/tar.gz/$sha" /tmp/h$num.tgz; then
    echo "RESULT $num FAIL fetch"; continue
  fi
  mkdir -p "/tmp/h$num" && tar xzf /tmp/h$num.tgz -C "/tmp/h$num" --strip-components=1
  saved=$IFS; IFS=','
  for m in $manifs; do
    IFS=$saved
    case "$m" in
      -*) rm -f "$d/${m#-}" ;;
      *) mkdir -p "$d/$(dirname "$m")" 2>/dev/null; cp "/tmp/h$num/$m" "$d/$m" 2>/dev/null ;;
    esac
    IFS=','
  done
  IFS=$saved
  if (cd "$d" && pnpm install --lockfile-only >/dev/null 2>&1); then
    echo "RESULT $num LOCK $lock"
    gzip -c "$d/$lock" | base64 | tr -d '\n' | fold -w 4000
    echo "END $num"
  else
    echo "RESULT $num FAIL install"
  fi
done
echo "REGEN_DONE"
"""


def gh(path, payload=None, method="POST"):
    args = ["gh", "api", path]
    if payload is not None:
        args += ["-X", method, "--input", "-"]
    r = subprocess.run(args, capture_output=True, text=True,
                       input=json.dumps(payload) if payload is not None else None)
    if r.returncode != 0:
        return None
    return json.loads(r.stdout) if r.stdout.strip() else {}


def kube(*a, inp=None):
    r = subprocess.run(["kubectl", *a], capture_output=True, text=True, input=inp)
    return r.returncode, (r.stdout + r.stderr).strip()


def classify(repo, n, base, force=False):
    """Return regen spec for PR n, or None if it isn't a lockfile-surface PR."""
    pr = gh(f"repos/{repo}/pulls/{n}")
    if not pr or (pr.get("state") != "open" and not force):
        print(f"  #{n}: not open — skip"); return None
    files = gh(f"repos/{repo}/pulls/{n}/files?per_page=300") or []
    locks = [f["filename"] for f in files if LOCK_RE.search(f["filename"])]
    if len(locks) != 1:
        print(f"  #{n}: {len(locks)} lockfiles touched — skip"); return None
    manifs = []
    for f in files:
        fn = f["filename"]
        if LOCK_RE.search(fn):
            continue
        if not MANIFEST_RE.search(fn):
            print(f"  #{n}: non-manifest file {fn} — skip"); return None
        manifs.append(("-" if f.get("status") == "removed" else "") + fn)
    if not manifs:
        print(f"  #{n}: no manifest changes — skip"); return None
    return {"num": n, "ref": pr["head"]["ref"], "sha": pr["head"]["sha"],
            "lock": locks[0], "manifs": manifs}


def run_regen(repo, base_sha, specs, ns, timeout, token):
    name = f"pnpm-regen-{specs[0]['num']}-{int(time.time()) % 10000}"
    envs = [{"name": "REPO", "value": repo},
            {"name": "BASE_SHA", "value": base_sha},
            {"name": "PRS", "value": "\n".join(
                f"{s['num']}|{s['sha']}|{s['lock']}|{','.join(s['manifs'])}"
                for s in specs)}]
    if token:
        envs.append({"name": "GH_TOKEN", "value": token})
    job = {"apiVersion": "batch/v1", "kind": "Job",
           "metadata": {"name": name, "namespace": ns,
                        "labels": {"app": "pnpm-regen"}},
           "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 1800,
                    "activeDeadlineSeconds": timeout,
                    "template": {"spec": {"restartPolicy": "Never", "containers": [{
                        "name": "regen", "image": IMAGE,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["/bin/sh", "-ec"], "args": [POD_SH],
                        "env": envs}]}}}}
    rc, out = kube("create", "-n", ns, "-f", "-", inp=json.dumps(job))
    if rc != 0:
        print(f"  job create failed: {out[-300:]}"); return {}
    try:
        deadline = time.time() + timeout + 60
        while time.time() < deadline:
            rc, cond = kube("get", "job", name, "-n", ns, "-o",
                            "jsonpath={.status.conditions[*].type}")
            if rc != 0 or re.search(
                    r"Complete|Failed|SuccessCriteriaMet|DeadlineExceeded", cond):
                break
            time.sleep(10)
        _, logs = kube("logs", f"job/{name}", "-n", ns)
    finally:
        kube("delete", "job", name, "-n", ns, "--ignore-not-found")
    results = {}
    for m in re.finditer(
            r"RESULT (\d+) (LOCK|FAIL)(?: (\S+))?\n(.*?)END \1", logs or "", re.S):
        num, kind, lock = int(m.group(1)), m.group(2), m.group(3)
        if kind == "LOCK":
            results[num] = gzip.decompress(
                base64.b64decode(re.sub(r"\s", "", m.group(4))))
    for s in specs:
        if s["num"] not in results:
            print(f"  #{s['num']}: regen failed (see job log)")
    return results


def push_lock(repo, spec, content, no_push):
    if b"lockfileVersion" not in content[:200]:
        print(f"  #{spec['num']}: artifact sanity check failed"); return False
    if no_push:
        os.makedirs("prlocks", exist_ok=True)
        open(f"prlocks/lock-{spec['num']}.yaml", "wb").write(content)
        print(f"  #{spec['num']}: wrote prlocks/lock-{spec['num']}.yaml (--no-push)")
        return True
    pr = gh(f"repos/{repo}/pulls/{spec['num']}")
    if not pr or pr["head"]["sha"] != spec["sha"]:
        print(f"  #{spec['num']}: head moved — not pushing stale lockfile")
        return False
    cur = gh(f"repos/{repo}/contents/{spec['lock']}?ref={spec['ref']}") or {}
    put = gh(f"repos/{repo}/contents/{spec['lock']}", method="PUT", payload={
        "message": f"chore(deps): regenerate {spec['lock']} after base merge",
        "content": base64.b64encode(content).decode(),
        "sha": cur.get("sha"), "branch": spec["ref"]})
    print(f"  #{spec['num']}: {'pushed lockfile' if put else 'push FAILED'}")
    return bool(put)


def main() -> int:
    ap = argparse.ArgumentParser()
    getattr(sys.stdout, "reconfigure", lambda **_: None)(line_buffering=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("prs", nargs="+", type=int)
    ap.add_argument("--repo", default=os.environ.get("GH_REPO"))
    ap.add_argument("--base", default="")
    ap.add_argument("--ns", default=NS)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="allow closed/merged PRs (artifact verification)")
    args = ap.parse_args()
    repo = args.repo or subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        capture_output=True, text=True).stdout.strip()
    if not repo:
        sys.exit("cannot resolve repo — set --repo or GH_REPO")
    base = args.base or (gh(f"repos/{repo}") or {}).get("default_branch", "main")
    ref = gh(f"repos/{repo}/git/refs/heads/{base}") or {}
    base_sha = (ref.get("object") or {}).get("sha")
    if not base_sha:
        sys.exit(f"cannot resolve base ref {base} on {repo}")

    specs = [s for s in (classify(repo, n, base, args.force) for n in args.prs)
             if s]
    if not specs:
        return 3
    if args.dry_run:
        for s in specs:
            print(f"  #{s['num']}: regen {s['lock']} <- {s['ref']} "
                  f"({len(s['manifs'])} manifests)")
        return 0

    results = run_regen(repo, base_sha, specs, args.ns, args.timeout,
                        os.environ.get("GH_TOKEN"))
    ok = [push_lock(repo, s, results[s["num"]], args.no_push)
          for s in specs if s["num"] in results]
    return 0 if ok and all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
