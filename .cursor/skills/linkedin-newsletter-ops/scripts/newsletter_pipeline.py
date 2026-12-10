"""Draft-to-published LinkedIn newsletter orchestrator for SocialAuto."""
from __future__ import annotations
import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_lib'))
from skill_http import api_login, load_env, request_status, upload
ROOT = Path(__file__).resolve().parents[4]
API = 'http://127.0.0.1:8083'
BRIDGE = 'http://127.0.0.1:9223'
SIDECAR = 'http://127.0.0.1:9225'
NOVNC = 'http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale'
DOCKER_EXE = '/mnt/c/Users/tbaltzakis/AppData/Local/Programs/DockerDesktop/resources/bin/docker.exe'
DOCKER_CLI = DOCKER_EXE if Path(DOCKER_EXE).exists() else 'docker'

def emit(stage, **data):
    print(json.dumps({'stage': stage, **data}, ensure_ascii=False), flush=True)

def parsed(raw):
    try:
        return json.loads(raw)
    except Exception:
        return {'raw': raw[:1000]}

def docker_exec_http(method, url, data=None, headers=None, timeout=60):
    """Reach local browser services when the WSL published-port path resets connections."""
    local_services = {
        ':9223': ('engagement-browser', '9223'),
        ':9225': ('dev-linkedin-browser-sidecar', '9225'),
    }
    match = next((item for item in local_services.items() if item[0] in url), None)
    if not match:
        return 0, {'error': 'no docker fallback for url'}
    container, port = match[1]
    path = url.split(port, 1)[1] or '/'
    cmd = [
        DOCKER_CLI, 'exec', '-i', container,
        'curl', '-sS', '--max-time', str(timeout), '-X', method,
        '-H', 'Content-Type: application/json',
    ]
    for key, value in (headers or {}).items():
        cmd.extend(['-H', f'{key}: {value}'])
    if data is not None:
        cmd.append('--data-binary')
        cmd.append('@-')
    cmd.extend(['-w', '\n%{http_code}', f'http://127.0.0.1:{port}{path}'])
    body_in = json.dumps(data).encode() if data is not None else b''
    try:
        out = subprocess.run(cmd, input=body_in, capture_output=True, timeout=timeout + 10)
    except Exception as exc:
        return 0, {'error': f'docker fallback failed: {exc}'}
    text = out.stdout.decode(errors='replace')
    if out.returncode != 0:
        detail = out.stderr.decode(errors='replace')[-300:]
        return 0, {'error': f'docker fallback curl rc={out.returncode}: {detail}'}
    body, sep, code = text.rpartition('\n')
    if not sep:
        return 0, {'error': 'docker fallback missing status'}
    try:
        return int(code.strip()), parsed(body)
    except Exception:
        return 0, {'error': 'docker fallback invalid status', 'raw': text[-300:]}


def http(method, url, data=None, headers=None, timeout=60):
    try:
        status, raw = request_status(method, url, data=data, headers=headers, timeout=timeout)
    except OSError as exc:
        status, raw = 0, str(exc)
    if status == 0 and (':9223' in url or ':9225' in url):
        return docker_exec_http(method, url, data=data, headers=headers, timeout=timeout)
    return status, parsed(raw)

def service_headers():
    token = load_env(ROOT / '.env').get('NEWSLETTER_SERVICE_TOKEN', '')
    if not token:
        raise SystemExit('NEWSLETTER_SERVICE_TOKEN missing from repo .env')
    return {'X-Service-Token': token}

def package_paths(package):
    pkg = Path(package) if Path(package).is_absolute() else (ROOT / package).resolve()
    return (pkg, pkg / 'newsletter-meta.json', pkg / 'newsletter.html', pkg / 'post_description.txt')

def load_package(package):
    pkg, meta_p, html_p, desc_p = package_paths(package)
    missing = [str(p) for p in (meta_p, html_p, desc_p) if not p.exists()]
    if missing:
        raise SystemExit('missing package files: ' + ', '.join(missing))
    return (pkg, json.loads(meta_p.read_text()), html_p.read_text(), desc_p.read_text())

def state_file(pkg):
    return pkg / '.newsletter-pipeline-state.json'

def load_state(pkg):
    try:
        return json.loads(state_file(pkg).read_text())
    except Exception:
        return {}

def save_state(pkg, state):
    state_file(pkg).write_text(json.dumps(state, indent=2, ensure_ascii=False) + '\n')

def audit(package):
    script = ROOT / '.devin/skills/linkedin-newsletter-optimizer/scripts/newsletter_optimizer.py'
    out = subprocess.run([sys.executable, str(script), '--package', package, '--mode', 'audit'], capture_output=True, text=True)
    try:
        data = json.loads(out.stdout)
    except Exception:
        data = {'stdout': out.stdout[-800:], 'stderr': out.stderr[-800:]}
    emit('audit', ok=out.returncode == 0, score=data.get('score'), summary=data.get('summary'))
    if out.returncode != 0:
        raise SystemExit('newsletter audit failed; fix fail checks before enqueue')
    return data

def upload_media(pkg, meta):
    state = load_state(pkg)
    cache = state.setdefault('media', {})
    token = None
    result = []
    for item in meta.get('media') or []:
        filename = item.get('filename') or item.get('file') or item.get('path')
        if item.get('asset_id'):
            result.append({'type': item.get('type', 'image'), 'asset_id': item['asset_id'], 'filename': filename})
            continue
        if not filename:
            raise SystemExit('media entry missing filename/asset_id')
        path = pkg / filename
        if not path.exists():
            raise SystemExit(f'media file missing: {filename}')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        asset_id = cache.get(digest, {}).get('asset_id')
        if not asset_id:
            if token is None:
                token = api_login(API)
            extra = {'alt_text': item.get('alt') or filename, 'tags': 'linkedin-newsletter,' + (meta.get('slug') or 'newsletter')}
            uploaded = upload('POST', f'{API}/api/v1/media/upload', str(path), extra=extra, token=token)
            asset_id = uploaded.get('id')
            cache[digest] = {'asset_id': asset_id, 'filename': filename}
            emit('media_uploaded', filename=filename, asset_id=asset_id)
        result.append({'type': item.get('type', 'image'), 'asset_id': asset_id, 'filename': filename})
    save_state(pkg, state)
    return result

def enqueue(package, hold_hours=2.0, dispatch_now=False):
    pkg, meta, html_body, post_description = load_package(package)
    audit(package)
    media = upload_media(pkg, meta)
    scheduled = None if dispatch_now else (datetime.now(timezone.utc) + timedelta(hours=hold_hours)).isoformat()
    payload = {'slug': meta['slug'], 'title': meta['title'], 'html_body': html_body, 'newsletter_name': meta.get('newsletter_name', 'The Cloudless Build Log'), 'seo_title': meta.get('seo_title') or meta['title'], 'seo_description': meta.get('seo_description'), 'post_description': post_description, 'category': meta.get('category'), 'min_words': meta.get('min_words', 1200), 'media': media, 'dry_run': bool(meta.get('dry_run', False)), 'browser': 'auto', 'render_cover': True, 'scheduled_for': scheduled, 'dispatch_now': dispatch_now}
    status, data = http('POST', f'{API}/api/v1/newsletter/issues', data=payload, headers=service_headers(), timeout=120)
    if status >= 400:
        raise SystemExit(f'enqueue failed HTTP {status}: {data}')
    state = load_state(pkg)
    state['issue'] = {'id': data.get('id'), 'slug': data.get('slug'), 'enqueued_at': datetime.now(timezone.utc).isoformat()}
    save_state(pkg, state)
    emit('enqueued', issue_id=data.get('id'), slug=data.get('slug'), created=data.get('created'), status=data.get('status'), scheduled_for=data.get('scheduled_for'))
    return data

def bridge_post(path, data=None, timeout=30):
    return http('POST', BRIDGE + path, data=data or {}, timeout=timeout)

def bridge_extract_cookies():
    status, data = bridge_post('/session/extract', {}, 60)
    cookies = data.get('cookies') or {}
    return cookies if status == 200 and cookies.get('li_at') else {}

def sidecar_logged_in():
    status, data = http('GET', SIDECAR + '/session', timeout=90)
    return (status == 200 and bool(data.get('logged_in')), data)

def sidecar_inject(cookies):
    wanted = {k: v for k, v in cookies.items() if k in {'li_at', 'JSESSIONID'}}
    return http('POST', SIDECAR + '/session', data={'cookies': wanted, 'verify': False}, timeout=90)

def ensure_auth(wait_minutes=0):
    ok, data = sidecar_logged_in()
    if ok:
        emit('auth', status='ready', source='sidecar')
        return True
    emit('auth', status='sidecar_not_ready', detail=str(data)[:240])
    status, st = http('GET', BRIDGE + '/session/status', timeout=15)
    if status != 200 or st.get('platform') != 'linkedin':
        bridge_post('/session/start', {'platform': 'linkedin', 'interactive': False}, 30)
    deadline = time.time() + wait_minutes * 60
    while True:
        _, st = http('GET', BRIDGE + '/session/status', timeout=15)
        cookies = {}
        if st.get('status') == 'done' or 'li_at' in (st.get('cookies_found') or []):
            cookies = bridge_extract_cookies()
        if cookies:
            istatus, inj = sidecar_inject(cookies)
            if istatus == 200:
                ok, verify = sidecar_logged_in()
                if ok:
                    emit('auth', status='ready', source='bridge_transplant')
                    return True
                emit('auth', status='transplant_verify_failed', detail=str(verify)[:240])
            else:
                emit('auth', status='transplant_inject_failed', detail=str(inj)[:240])
        if time.time() >= deadline:
            emit('human_gate', needed='linkedin_login', novnc_url=NOVNC, message='Log in to LinkedIn once in noVNC; solve CAPTCHA/security check manually, then rerun auth or run.')
            return False
        time.sleep(20)

def dryrun(issue, timeout=900):
    script = ROOT / '.devin/skills/linkedin-newsletter-ops/scripts/newsletter_media_dryrun.py'
    emit('dryrun_started', issue=issue)
    out = subprocess.run([sys.executable, str(script), issue, '--timeout', str(timeout)], capture_output=True, text=True, timeout=timeout + 60)
    if out.stdout:
        print(out.stdout[-5000:])
    if out.stderr:
        print(out.stderr[-2000:], file=sys.stderr)
    emit('dryrun_finished', ok=out.returncode == 0, exit_code=out.returncode)
    return out.returncode == 0

def get_issue(issue):
    status, data = http('GET', f'{API}/api/v1/newsletter/issues/{issue}', headers=service_headers(), timeout=30)
    if status >= 400:
        raise SystemExit(f'issue lookup failed HTTP {status}: {data}')
    return data

def dispatch(issue):
    status, data = http('POST', f'{API}/api/v1/newsletter/issues/{issue}/dispatch', headers=service_headers(), timeout=60)
    if status >= 400:
        raise SystemExit(f'dispatch failed HTTP {status}: {data}')
    emit('dispatched', issue_id=data.get('id'), status=data.get('status'))
    return data

def watch(issue, minutes=25):
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        data = get_issue(issue)
        status = data.get('status')
        emit('watch', status=status, article_url=data.get('article_url'), last_error=(data.get('last_error') or '')[:240])
        if status in {'published', 'dryrun'}:
            return True
        if status in {'failed', 'cancelled'}:
            return False
        time.sleep(30)
    emit('watch_timeout', issue=issue)
    return False

def cmd_run(args):
    issue = enqueue(args.package, args.hold_hours, args.dispatch_now)
    if not ensure_auth(args.wait_auth_minutes):
        return 2
    iid = issue.get('id') or args.issue
    if args.dry_run_first and (not dryrun(str(iid), args.dryrun_timeout)):
        return 1
    if args.dispatch_now:
        dispatch(str(iid))
        return 0 if watch(str(iid), args.watch_minutes) else 1
    emit('queued', message='issue is queued for the normal SocialAuto dispatch sweep')
    return 0

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)

    def pkg_cmd(name):
        q = sub.add_parser(name)
        q.add_argument('--package', required=True)
        q.add_argument('--hold-hours', type=float, default=2.0)
        q.add_argument('--dispatch-now', action='store_true')
        return q
    pkg_cmd('enqueue')
    q = sub.add_parser('auth')
    q.add_argument('--wait-minutes', type=int, default=0)
    q = sub.add_parser('dryrun')
    q.add_argument('--issue', required=True)
    q.add_argument('--timeout', type=int, default=900)
    q = sub.add_parser('dispatch')
    q.add_argument('--issue', required=True)
    q.add_argument('--watch-minutes', type=int, default=25)
    q = sub.add_parser('watch')
    q.add_argument('--issue', required=True)
    q.add_argument('--minutes', type=int, default=25)
    q = pkg_cmd('run')
    q.add_argument('--issue', default='')
    q.add_argument('--wait-auth-minutes', type=int, default=0)
    q.add_argument('--dry-run-first', action='store_true')
    q.add_argument('--dryrun-timeout', type=int, default=900)
    q.add_argument('--watch-minutes', type=int, default=25)
    args = p.parse_args()
    if args.cmd == 'enqueue':
        enqueue(args.package, args.hold_hours, args.dispatch_now)
        return 0
    if args.cmd == 'auth':
        return 0 if ensure_auth(args.wait_minutes) else 2
    if args.cmd == 'dryrun':
        return 0 if dryrun(args.issue, args.timeout) else 1
    if args.cmd == 'dispatch':
        dispatch(args.issue)
        return 0 if watch(args.issue, args.watch_minutes) else 1
    if args.cmd == 'watch':
        return 0 if watch(args.issue, args.minutes) else 1
    return cmd_run(args)
if __name__ == '__main__':
    raise SystemExit(main())
