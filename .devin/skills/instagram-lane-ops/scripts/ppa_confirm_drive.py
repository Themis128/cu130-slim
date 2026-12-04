#!/usr/bin/env python3
"""ppa_confirm_drive.py — drive the IG-app PPA confirm wizard end-to-end.

Path (verified 2026-12-04): profile tab -> Edit profile -> scroll to
'Public business information' -> row 'Facebook / cloudless.gr / Confirm'
-> review screens (Continue x2) -> 'Confirm Connection' -> FB account
review -> Continue -> done. Final step can fail Meta-side with
'Something went wrong' — retryable. Requires the instagram.com login to
be warm in the custom-tab cookie jar (or the autofill sheet appears —
handled best-effort).

Usage: ADB_SERIAL=100.84.31.85:46631 python3 ppa_confirm_drive.py
Exit: 0 reached-end-or-no-row, 1 nav-failure, 2 server-error, 3 login-wall
"""
import sys, time, re
sys.path.insert(0, '/home/tbaltzakis/cu130-slim/.devin/skills/ig-account-switch-ops/scripts')
import ig_acct_drive as d

dev = d.pick_device()

def scr():
    return d.screen_text(dev).replace('\n', ' | ').lower()

def tap_exact(label, any_node=False):
    xml = d.dump(dev)
    best = None
    for m in re.finditer(r'<node([^>]+)/?>', xml):
        a = m.group(1)
        if not any_node and 'clickable="true"' not in a:
            continue
        t = re.search(r'text="([^"]+)"', a) or re.search(r'content-desc="([^"]+)"', a)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', a)
        if t and b and t.group(1).strip().lower() == label.lower():
            x1, y1, x2, y2 = map(int, b.groups())
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            if 'clickable="true"' in a:
                d.tap_xy(dev, cx, cy)
                return True
            best = (cx, cy)
    if best and any_node:
        d.tap_xy(dev, *best)
        return True
    return False

def log(m):
    print(m, flush=True)

d.sh('am force-stop com.instagram.android', dev)
d.sh('monkey -p com.instagram.android -c android.intent.category.LAUNCHER 1', dev)
time.sleep(8)
hit = d.find_box(dev, 'Profile', ymin=2000)
if hit:
    d.tap_xy(dev, hit[1], hit[2])
else:
    d.tap_xy(dev, 1000, 2130)
time.sleep(5)
s = scr()
if 'edit profile' not in s:
    log('nav-fail: not on profile')
    sys.exit(1)
# tap the Edit profile BUTTON precisely (avoid rows like pronouns)
if not tap_exact('edit profile'):
    d.tap_text(dev, 'Edit profile', timeout=6)
time.sleep(5)
s = scr()
if 'username' not in s or 'bio' not in s:
    log('nav-fail: not on edit profile: ' + s[:120])
    sys.exit(1)
for i in range(5):
    s = scr()
    if 'public business' in s and 'confirm' in s:
        break
    d.sh('input swipe 540 1400 540 1000 300', dev)
    time.sleep(1.8)
else:
    log('no confirm row — already confirmed or row renamed: ' + scr()[:150])
    sys.exit(0)
# tap the row's Confirm precisely
if not (tap_exact('confirm') or tap_exact('confirm', any_node=True)):
    log('nav-fail: confirm row not tappable')
    sys.exit(1)
time.sleep(7)
log('entered wizard: ' + scr()[:120])

deadline = time.time() + 150
while time.time() < deadline:
    s = scr()
    if 'something went wrong' in s:
        log('server-error at final step')
        sys.exit(2)
    if 'edit profile' in s and 'public business' in s:
        log('returned to edit profile — done')
        sys.exit(0)
    if 'all set' in s or 'connection confirmed' in s or "you're connected" in s:
        log('success')
        sys.exit(0)
    if 'log in' in s and 'password' in s and 'continue' not in s:
        log('login-wall')
        sys.exit(3)
    for lbl in ('continue', 'confirm connection', 'confirm'):
        if tap_exact(lbl):
            log('tapped ' + lbl)
            time.sleep(6)
            break
    else:
        time.sleep(3)
log('timeout')
sys.exit(1)
