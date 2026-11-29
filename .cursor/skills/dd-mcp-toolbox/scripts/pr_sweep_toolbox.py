"""PR sweep via DD MCP toolbox — list open PRs, read check status, fire
update-branch on every non-failing one. Falls back to the direct
github-mcp-server lane when the gateway/secrets engine is wedged.

Usage:
    GITHUB_TOKEN=$(grep -oP '^GITHUB_TOKEN=\\K.*' .env) \
        python3 pr_sweep_toolbox.py [--direct]

    --direct : skip the gateway, spawn github-mcp-server image directly
               (unprefixed tool names).
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REPO = {"owner": "Themis128", "repo": "cu130-slim"}
FAIL_WORDS = ("fail", "error", "cancel")


def prefix(name, direct):
    return name if direct else f"github-official__{name}"


def main(direct=False):
    pat = os.environ.get("GITHUB_TOKEN", "")
    if direct:
        from direct_server_mcp import connect_github
        g = connect_github(pat, timeout=60)
    else:
        from dd_mcp_daemon import connect
        g = connect(profile="github")

    prs = json.loads(g.tool_text(prefix("list_pull_requests", direct),
                                 {**REPO, "state": "open", "perPage": 30}))
    print(f"{len(prs)} open PRs", flush=True)

    for pr in prs:
        n = pr["number"]
        st = g.tool_text(prefix("pull_request_read", direct),
                         {**REPO, "pullNumber": n, "method": "get_status"}, timeout=60)
        try:
            sdata = json.loads(st)
            states = ([f"{c.get('context') or c.get('name')}:{c.get('state') or c.get('conclusion')}"
                       for c in sdata] if isinstance(sdata, list) else [str(sdata)[:120]])
        except Exception:
            states = [st[:120]]
        fails = [s for s in states if any(k in s.lower() for k in FAIL_WORDS)]
        print(f"#{n} {pr['head']['ref'][:45]} | checks={len(states)} fails={fails[:3]}", flush=True)
        if not fails:
            ut = g.tool_text(prefix("update_pull_request_branch", direct),
                             {**REPO, "pullNumber": n}, timeout=60)
            print(f"   update-branch -> {ut[:150]}", flush=True)
        else:
            print("   skipped (failing checks)", flush=True)
    g.close()


if __name__ == "__main__":
    main(direct="--direct" in sys.argv)
