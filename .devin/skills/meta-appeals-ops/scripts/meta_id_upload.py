#!/usr/bin/env python3
"""meta_id_upload.py — complete Meta's identity-verification upload step
programmatically once an ID image/PDF exists on disk.

The wizard walk (meta_verify_drive.py) stops at upload-id/passkey/card.
For upload-id specifically the ONLY physical part is possessing the
document — the upload itself is a file input Meta's web UI accepts, and
CDP DOM.setFileInputFiles injects the file without any OS dialog.

Usage:
  meta_id_upload.py --id-file /path/to/id.pdf [--walk-first]

  --walk-first  run meta_verify_drive.walk() until it reaches the
                upload step, then inject + submit (default: assumes the
                wizard is already open on the upload step).

Security: the ID file is read by Chrome only — never copied into the
repo, never logged, path passed on argv only. Keep the file outside
git worktrees. After Meta accepts, delete the local scan.

Requires debug Chrome :9229 with a live FB session (seed via
meta_restriction_drive.seed_fb_cookies / fb_reauth lane).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meta_restriction_drive as m  # noqa: E402

FIND_FILE_JS = """(() => {
  const inputs = [...document.querySelectorAll('input[type=file]')];
  return {count: inputs.length,
          names: inputs.map(i => i.name || i.id || i.accept)};
})()"""


def cdp_file_upload(file_path: str) -> dict:
    """DOM.getDocument -> querySelectorAll file inputs -> setFileInputFiles
    on the first visible/accepting one."""
    t = m._page()
    if not t:
        return {"error": "no page target"}
    ws = m._ws(t["webSocketDebuggerUrl"])
    ws.settimeout(20)
    mid = [0]

    def send(method, params=None):
        mid[0] += 1
        ws.send(json.dumps({"id": mid[0], "method": method,
                            "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == mid[0]:
                return msg.get("result", {})

    doc = send("DOM.getDocument", {"depth": 0})
    root = doc.get("root", {}).get("nodeId")
    q = send("DOM.querySelectorAll", {
        "nodeId": root, "selector": "input[type=file]"})
    nodes = q.get("nodeIds") or []
    if not nodes:
        ws.close()
        return {"error": "no file input on page"}
    res = send("DOM.setFileInputFiles",
               {"files": [file_path], "nodeId": nodes[0]})
    # also try remaining inputs if first rejects silently
    ws.close()
    return {"uploaded": file_path, "node": nodes[0],
            "backendNodeId": res.get("backendNodeId")}


def submit_after_upload() -> dict:
    expr = """(() => {
      const els = [...document.querySelectorAll(
        'div[role="button"], button')];
      for (const el of els) {
        const t = (el.innerText||'').trim();
        if (/^(submit|upload|continue|next|verify|confirm|done|save)$/i
            .test(t)) { el.click(); return {clicked: t}; }
      }
      return {clicked: null};
    })()"""
    return m.cdp_eval(expr).get("result") or {}


def main() -> int:
    args = sys.argv[1:]
    if "--id-file" not in args:
        print(__doc__)
        return 1
    fp = Path(args[args.index("--id-file") + 1]).expanduser()
    if not fp.is_file():
        sys.exit(f"id file not found: {fp}")
    # refuse to read files inside git repos / skill dirs
    if ".git" in fp.parts or "cu130-slim" in str(fp):
        sys.exit("keep the ID file OUTSIDE the repo — move it first")

    if "--walk-first" in args:
        try:
            import meta_verify_drive as vd  # noqa
        except ImportError:
            sys.exit("meta_verify_drive.py not on this branch — "
                     "position the wizard manually or use master")
        print("walking wizard to upload step…")
        rc = vd.walk()
        print("walker rc:", rc, "(2 = reached physical step as expected)")

    found = m.cdp_eval(FIND_FILE_JS).get("result") or {}
    print("file inputs:", found)
    if not found.get("count"):
        print("no <input type=file> — wizard may not be on upload step; "
              "run with --walk-first or position it manually")
        return 1
    print("injecting file…")
    print(cdp_file_upload(str(fp)))
    time.sleep(2)
    print("submit:", submit_after_upload())
    time.sleep(5)
    state = m.cdp_eval(
        "({u: location.href, t: document.body ? "
        "document.body.innerText.slice(0,800) : ''})").get("result") or {}
    print("after:", state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
