"""CDP driver for the debug-Chrome wizard lanes (Meta developer console etc).

Real-input clicking (Input.dispatchMouseEvent) — React apps ignore synthetic
el.click(). Built 2026-12-09 for the Meta App Review wizard. Runs from WSL
against the cdp_relay on the Windows host (0.0.0.0:9229 -> 127.0.0.1:9229).

Usage:
    from cdpdrive import Tab
    tab = Tab('app-review')          # any substring of the tab url
    tab.click_text('In 1 use case')
    tab.evaluate('location.href')
"""
import json, os, time, urllib.request, websocket

# Tailscale CGNAT survives the host's vSwitch subnet churn (192.168.x moved
# before); override with CDP_HOST if the LAN bind is preferred.
HOST = os.environ.get('CDP_HOST', '100.83.120.93:9229')

def tabs(retries=4):
    for i in range(retries):
        try:
            return json.load(urllib.request.urlopen(f'http://{HOST}/json', timeout=6))
        except Exception:
            time.sleep(2)
    raise RuntimeError('relay unreachable')

class Tab:
    def __init__(self, url_part):
        self.url_part = url_part
        self.ws = None
        self.mid = 0
        self.connect()

    def connect(self):
        t = [x for x in tabs() if self.url_part in x.get('url','')][0]
        if self.ws:
            try: self.ws.close()
            except Exception: pass
        self.ws = websocket.create_connection(
            t['webSocketDebuggerUrl'].replace('localhost', HOST.split(':')[0]),
            timeout=20, suppress_origin=True)
        self.tab_id = t['id']

    def cmd(self, method, params=None):
        self.mid += 1
        mid = self.mid
        try:
            self.ws.send(json.dumps({'id': mid, 'method': method, 'params': params or {}}))
        except Exception:
            self.connect()
            self.ws.send(json.dumps({'id': mid, 'method': method, 'params': params or {}}))
        deadline = time.time() + 20
        while time.time() < deadline:
            msg = json.loads(self.ws.recv())
            if msg.get('id') == mid:
                return msg.get('result', {})
        raise TimeoutError(method)

    def evaluate(self, expr):
        r = self.cmd('Runtime.evaluate', {'expression': expr, 'returnByValue': True, 'awaitPromise': True})
        return r.get('result', {}).get('value')

    def click_text(self, text, exact=True, nth=0):
        expr = '''
(() => {
  const els = [...document.querySelectorAll('a, button, span, div, [role=button]')].filter(e => {
    const t = (e.innerText || '').trim();
    return %s ? t === %s : t.includes(%s);
  }).filter(e => e.offsetParent !== null);
  const el = els[%d];
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {x: r.x + r.width/2, y: r.y + r.height/2};
})()
''' % ('true' if exact else 'false', json.dumps(text), json.dumps(text), nth)
        pos = self.evaluate(expr)
        if not pos:
            return False
        x, y = pos['x'], pos['y']
        for t in ('mousePressed', 'mouseReleased'):
            self.cmd('Input.dispatchMouseEvent', {
                'type': t, 'x': x, 'y': y, 'button': 'left', 'clickCount': 1,
                **({'buttons': 1} if t == 'mousePressed' else {})
            })
        return True
