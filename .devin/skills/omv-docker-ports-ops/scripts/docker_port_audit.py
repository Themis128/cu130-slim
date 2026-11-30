#!/usr/bin/env python3
"""Audit OMV docker published ports for stale iptables DOCKER-chain ACCEPT rules.

Failure mode: after a docker daemon flap / container recreate, the nat-table
DNAT rules update to the new container IP but the filter-table per-port ACCEPT
rules stay pinned to the old IP -> external traffic times out while local
curl (docker-proxy) still works.

Runs over ssh against the OMV host. Exit 1 when drift is found.

Usage:
    python3 docker_port_audit.py                 # audit, print drift
    python3 docker_port_audit.py --json          # machine-readable
    python3 docker_port_audit.py --fix           # restart drifted containers
"""

import json
import re
import subprocess
import sys

SSH = [
    "ssh", "-i", "/home/tbaltzakis/.ssh/omv_id_rsa",
    "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
    "tbaltzakis@100.74.191.58",
]

REMOTE_SCRIPT = r'''
import json, subprocess, re

def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout

# container name -> {published_port: container_port} plus current IPs
ps = sh("docker ps --format '{{.Names}}'")
containers = [c for c in ps.splitlines() if c]
info = {}
for c in containers:
    fmt = "{{json .NetworkSettings.Networks}}|{{json .HostConfig.PortBindings}}"
    out = sh(f"docker inspect {c} --format '{fmt}'")
    try:
        nets_raw, ports_raw = out.strip().split("|", 1)
        nets = json.loads(nets_raw)
        ports = json.loads(ports_raw)
    except Exception:
        continue
    ip = None
    for n, v in nets.items():
        if v.get("IPAddress"):
            ip = v["IPAddress"]
            net = n
            break
    pubs = []
    for ctr, binds in (ports or {}).items():
        if not binds:
            continue
        cport = int(ctr.split("/")[0])
        for b in binds:
            hport = int(b.get("HostPort", "0"))
            if hport:
                pubs.append((hport, cport))
    if ip and pubs:
        info[c] = {"ip": ip, "net": net, "pubs": pubs}

# nat DNAT map: host port -> container ip:port
dnat = {}
for line in sh("sudo -n iptables -t nat -L DOCKER -n").splitlines():
    m = re.search(r"dpt:(\d+).*to:(\d+\.\d+\.\d+\.\d+):(\d+)", line)
    if m:
        dnat[int(m.group(1))] = (m.group(2), int(m.group(3)))

# filter ACCEPT map: (container ip, dport) present?
accept = set()
for line in sh("sudo -n iptables -L DOCKER -n").splitlines():
    if "ACCEPT" not in line:
        continue
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+tcp dpt:(\d+)", line)
    if m:
        accept.add((m.group(1), int(m.group(2))))
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+udp dpt:(\d+)", line)
    if m:
        accept.add((m.group(1), int(m.group(2))))

drift = []
for name, d in info.items():
    for hport, cport in d["pubs"]:
        target = dnat.get(hport)
        if not target:
            drift.append({"container": name, "port": hport,
                          "issue": "no DNAT rule"})
            continue
        tip, tport = target
        # container's own ip may differ from DNAT target if multi-net; check accept for DNAT target
        if (tip, tport) not in accept:
            drift.append({"container": name, "port": hport,
                          "dnat_to": f"{tip}:{tport}",
                          "container_ip": d["ip"],
                          "issue": "stale/missing filter ACCEPT"})
print(json.dumps({"containers": len(info), "published": sum(len(d['pubs']) for d in info.values()), "drift": drift}))
'''


def ssh_run(script: str) -> str:
    # Feed the python script over stdin: ssh arg-joining mangles the quoting.
    r = subprocess.run(
        SSH + ["python3 -"], input=script,
        capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        sys.exit(2)
    return r.stdout


def main() -> int:
    as_json = "--json" in sys.argv
    fix = "--fix" in sys.argv
    out = ssh_run(REMOTE_SCRIPT)
    # remote prints a single JSON line
    line = out.strip().splitlines()[-1]
    report = json.loads(line)

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"containers={report['containers']} published_ports={report['published']} drifted={len(report['drift'])}")
        for d in report["drift"]:
            print(f"  DRIFT {d['container']}:{d['port']} -> {d.get('dnat_to','?')} ({d['issue']})")

    if fix and report["drift"]:
        names = sorted({d["container"] for d in report["drift"]})
        print(f"restarting: {' '.join(names)}")
        r = subprocess.run(
            SSH + ["docker restart " + " ".join(names)],
            capture_output=True, text=True, timeout=180)
        sys.stdout.write(r.stdout)
        sys.stderr.write(r.stderr)
        return _reaudit(as_json)
    return 1 if report["drift"] else 0


def _reaudit(as_json: bool) -> int:
    import time
    time.sleep(8)
    out = ssh_run(REMOTE_SCRIPT)
    report = json.loads(out.strip().splitlines()[-1])
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"post-fix drifted={len(report['drift'])}")
        for d in report["drift"]:
            print(f"  STILL DRIFTED {d['container']}:{d['port']} ({d['issue']})")
    return 1 if report["drift"] else 0


if __name__ == "__main__":
    sys.exit(main())
