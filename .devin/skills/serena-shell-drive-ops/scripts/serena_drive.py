#!/usr/bin/env python3
"""Drive the WSL cutover through serena MCP — every step is a serena execute_shell_command call."""
import json, re, subprocess, sys, threading, queue, time

proc = subprocess.Popen(
    ['serena', 'start-mcp-server'],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)

outq = queue.Queue()
def reader():
    for line in proc.stdout:
        line = line.strip()
        if line.startswith('{'):
            outq.put(line)
threading.Thread(target=reader, daemon=True).start()

_id = [0]
def rpc(method, params=None, timeout=120):
    _id[0] += 1
    rid = _id[0]
    msg = {'jsonrpc': '2.0', 'id': rid, 'method': method}
    if params is not None:
        msg['params'] = params
    proc.stdin.write(json.dumps(msg) + '\n')
    proc.stdin.flush()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            line = outq.get(timeout=2)
        except queue.Empty:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get('id') == rid:
            return d
    return {'error': 'timeout'}

def notify(method, params=None):
    msg = {'jsonrpc': '2.0', 'method': method}
    if params is not None:
        msg['params'] = params
    proc.stdin.write(json.dumps(msg) + '\n')
    proc.stdin.flush()

r = rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'mig-driver', 'version': '1.0'}}, timeout=60)
if 'result' not in r:
    print('HANDSHAKE-FAIL', json.dumps(r)[:200]); sys.exit(1)
notify('notifications/initialized')
print('serena-handshake=ok', flush=True)

# multi-session: initial_instructions first, capture session id, then activate project
SESSION = [None]
ri = rpc('tools/call', {'name': 'initial_instructions', 'arguments': {}}, timeout=90)
sess = None
if 'result' in ri:
    txt = json.dumps(ri['result'])
    m = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', txt)
    if m:
        sess = m.group(1)
if sess:
    SESSION[0] = sess
print('session=' + str(sess), flush=True)

def with_sess(args):
    a = dict(args)
    a['session'] = SESSION[0] or 'default'
    return a

ra = rpc('tools/call', {'name': 'activate_project', 'arguments': with_sess({'project': 'cu130-slim'})}, timeout=90)
print('activate:', ('ok' if 'result' in ra else json.dumps(ra)[:150]), flush=True)

def serena_shell(cmd, timeout=240):
    args = with_sess({'command': cmd})
    r = rpc('tools/call', {'name': 'execute_shell_command', 'arguments': args}, timeout=timeout)
    if 'result' in r:
        content = r['result'].get('content', [])
        return '\n'.join(c.get('text', '') for c in content if isinstance(c, dict))
    return 'TOOL-ERROR: ' + json.dumps(r)[:300]

step = sys.argv[1] if len(sys.argv) > 1 else 'probe'
rest = ' '.join(sys.argv[2:]) if len(sys.argv) > 2 else ''

if step == 'probe':
    print(serena_shell('echo serena-lane-ok')[:300])
elif step == 'shell':
    print(serena_shell(rest, timeout=560)[:3000])
elif step == 'file':
    with open(rest) as f:
        print(serena_shell(f.read(), timeout=560)[:3000])
proc.terminate()
