#!/usr/bin/env python3
"""kubernetes MCP server — kubectl wrapper over stdio JSON-RPC.

Tools: k8s_get, k8s_apply, k8s_delete, k8s_logs, k8s_exec, k8s_scale,
k8s_context, k8s_rollout, k8s_events, k8s_top, k8s_run_job.
"""
import json, subprocess, sys, shlex, tempfile, os

KUBECTL = os.environ.get("KUBECTL_BIN", "kubectl")
MAX_OUT = 30000

def run(args, stdin_data=None, timeout=120):
    try:
        p = subprocess.run([KUBECTL] + args, input=stdin_data,
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        return out[:MAX_OUT] if out.strip() else f"(exit {p.returncode})"
    except subprocess.TimeoutExpired:
        return "ERROR: kubectl timed out"
    except FileNotFoundError:
        return "ERROR: kubectl not found on PATH"
    except Exception as e:
        return f"ERROR: {e}"

TOOLS = [
    {"name": "k8s_get", "description": "kubectl get resources (resource e.g. 'pods', ns, output like '-o json', labels selector)",
     "inputSchema": {"type": "object", "properties": {
        "resource": {"type": "string"}, "ns": {"type": "string", "default": "default"},
        "name": {"type": "string"}, "output": {"type": "string", "default": "wide"},
        "selector": {"type": "string"}}, "required": ["resource"]}},
    {"name": "k8s_apply", "description": "kubectl apply a YAML manifest string",
     "inputSchema": {"type": "object", "properties": {
        "manifest": {"type": "string"}}, "required": ["manifest"]}},
    {"name": "k8s_delete", "description": "kubectl delete a resource",
     "inputSchema": {"type": "object", "properties": {
        "resource": {"type": "string"}, "name": {"type": "string"},
        "ns": {"type": "string", "default": "default"}}, "required": ["resource", "name"]}},
    {"name": "k8s_logs", "description": "kubectl logs (pod name or -l selector, tail lines)",
     "inputSchema": {"type": "object", "properties": {
        "pod": {"type": "string"}, "selector": {"type": "string"},
        "ns": {"type": "string", "default": "default"}, "tail": {"type": "integer", "default": 50},
        "container": {"type": "string"}, "previous": {"type": "boolean"}}, }},
    {"name": "k8s_exec", "description": "kubectl exec a command in a pod",
     "inputSchema": {"type": "object", "properties": {
        "pod": {"type": "string"}, "cmd": {"type": "string"},
        "ns": {"type": "string", "default": "default"},
        "container": {"type": "string"}}, "required": ["pod", "cmd"]}},
    {"name": "k8s_scale", "description": "kubectl scale a deployment/statefulset",
     "inputSchema": {"type": "object", "properties": {
        "resource": {"type": "string"}, "name": {"type": "string"},
        "replicas": {"type": "integer"}, "ns": {"type": "string", "default": "default"}},
        "required": ["resource", "name", "replicas"]}},
    {"name": "k8s_context", "description": "kubectl config current-context + cluster info",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "k8s_rollout", "description": "kubectl rollout status/restart (action: status|restart|undo)",
     "inputSchema": {"type": "object", "properties": {
        "action": {"type": "string", "default": "status"},
        "resource": {"type": "string"}, "name": {"type": "string"},
        "ns": {"type": "string", "default": "default"}}, "required": ["resource", "name"]}},
    {"name": "k8s_events", "description": "kubectl get events sorted by time",
     "inputSchema": {"type": "object", "properties": {
        "ns": {"type": "string", "default": "default"}, "tail": {"type": "integer", "default": 30}}}},
    {"name": "k8s_top", "description": "kubectl top nodes/pods",
     "inputSchema": {"type": "object", "properties": {
        "resource": {"type": "string", "default": "nodes"}, "ns": {"type": "string"}}, }},
    {"name": "k8s_run_job", "description": "Create a Job from a CronJob (or run an ad-hoc job pod)",
     "inputSchema": {"type": "object", "properties": {
        "from_cronjob": {"type": "string"}, "job_name": {"type": "string"},
        "ns": {"type": "string", "default": "default"}, "image": {"type": "string"},
        "command": {"type": "string"}}, }},
]

def call(name, args):
    ns = args.get("ns", "default")
    if name == "k8s_get":
        cmd = ["get", args["resource"], "-n", ns]
        if args.get("name"): cmd.append(args["name"])
        if args.get("output"):
            cmd += ["-o", args["output"]] if " " not in args["output"] else shlex.split(args["output"])
        if args.get("selector"): cmd += ["-l", args["selector"]]
        return run(cmd)
    if name == "k8s_apply":
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(args["manifest"]); path = f.name
        try:
            return run(["apply", "-f", path])
        finally:
            os.unlink(path)
    if name == "k8s_delete":
        return run(["delete", args["resource"], args["name"], "-n", ns])
    if name == "k8s_logs":
        cmd = ["logs", "-n", ns]
        if args.get("selector"): cmd += ["-l", args["selector"]]
        elif args.get("pod"): cmd.append(args["pod"])
        if args.get("container"): cmd += ["-c", args["container"]]
        if args.get("previous"): cmd.append("-p")
        cmd += ["--tail", str(args.get("tail", 50))]
        return run(cmd)
    if name == "k8s_exec":
        cmd = ["exec", "-n", ns, args["pod"]]
        if args.get("container"): cmd += ["-c", args["container"]]
        cmd += ["--"] + shlex.split(args["cmd"])
        return run(cmd)
    if name == "k8s_scale":
        return run(["scale", args["resource"], args["name"], "-n", ns,
                    f"--replicas={args['replicas']}"])
    if name == "k8s_context":
        return run(["config", "current-context"]) + "\n" + run(["cluster-info"])
    if name == "k8s_rollout":
        return run(["rollout", args.get("action", "status"), args["resource"],
                    args["name"], "-n", ns])
    if name == "k8s_events":
        out = run(["get", "events", "-n", ns, "--sort-by=.lastTimestamp"])
        lines = out.strip().splitlines()
        return "\n".join(lines[:1] + lines[-args.get("tail", 30):])
    if name == "k8s_top":
        cmd = ["top", args.get("resource", "nodes")]
        if args.get("ns"): cmd += ["-n", args["ns"]]
        return run(cmd)
    if name == "k8s_run_job":
        if args.get("from_cronjob"):
            jn = args.get("job_name") or f"{args['from_cronjob']}-manual"
            return run(["create", "job", jn, f"--from=cronjob/{args['from_cronjob']}", "-n", ns])
        if args.get("image") and args.get("command"):
            jn = args.get("job_name", "adhoc-job")
            return run(["create", "job", jn, "-n", ns, f"--image={args['image']}",
                        "--"] + shlex.split(args["command"]))
        return "ERROR: needs from_cronjob OR image+command"
    return f"ERROR: unknown tool {name}"

def reply(req_id, result=None, error=None):
    r = {"jsonrpc": "2.0", "id": req_id}
    if error: r["error"] = {"code": -32603, "message": error}
    else: r["result"] = result
    print(json.dumps(r), flush=True)

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, req_id = req.get("method"), req.get("id")
        if method == "initialize":
            reply(req_id, {"protocolVersion": req.get("params", {}).get("protocolVersion", "2024-11-05"),
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "kubernetes", "version": "1.0.0"}})
        elif method == "notifications/initialized" or method == "ping":
            if req_id is not None and method == "ping": reply(req_id, {})
        elif method == "tools/list":
            reply(req_id, {"tools": TOOLS})
        elif method == "tools/call":
            p = req.get("params", {})
            out = call(p.get("name"), p.get("arguments") or {})
            reply(req_id, {"content": [{"type": "text", "text": out}]})
        else:
            if req_id is not None:
                reply(req_id, error=f"unsupported method {method}")

if __name__ == "__main__":
    main()
