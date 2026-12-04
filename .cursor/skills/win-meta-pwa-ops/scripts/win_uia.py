# win_uia.py — Windows-side UI driver for Meta PWA / Store-app surfaces.
# Runs ON Windows (C:\Python via uiautomation). Stage via deploy.sh, then call
# from WSL:  winps -NoProfile -Command 'python C:\Users\tbaltzakis\devin-scripts\win_uia.py <cmd> ...'
#
# Subcommands:
#   windows                       list top-level windows: type|class|title|rect
#   shot <substr> <out.png>       PrintWindow capture (works when occluded/minimized-state)
#   dump <substr> [depth]         named controls (Edit/Button/Link/Text/CheckBox) with rects
#   text <substr>                 concatenated visible text -> state classification
#   activate <substr>             ShowWindow+SetForegroundWindow on matching window
#   click <x> <y>                 physical mouse click at screen coords
#   type <text>                   SendKeys literal text into focused control
#   key <key>                     SendKeys token: {TAB} {ENTER} {ESC} {F5} ...
#   wait-title <substr> [secs]    exit 0 when a matching window exists

import sys, time, ctypes
from ctypes import wintypes

import uiautomation as auto

u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
u32.GetWindowDC.restype = wintypes.HANDLE
u32.PrintWindow.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.UINT]
g32.CreateCompatibleDC.restype = wintypes.HANDLE
g32.CreateCompatibleDC.argtypes = [wintypes.HANDLE]
g32.CreateCompatibleBitmap.restype = wintypes.HANDLE
g32.CreateCompatibleBitmap.argtypes = [wintypes.HANDLE, wintypes.INT, wintypes.INT]
g32.SelectObject.restype = wintypes.HANDLE
g32.SelectObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
g32.GetDIBits.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.UINT,
                          wintypes.UINT, wintypes.LPVOID, ctypes.c_void_p, wintypes.UINT]
g32.DeleteObject.argtypes = [wintypes.HANDLE]
g32.DeleteDC.argtypes = [wintypes.HANDLE]
u32.ReleaseDC.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
u32.SetCursorPos.argtypes = [wintypes.INT, wintypes.INT]
u32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                            wintypes.DWORD, ctypes.POINTER(wintypes.ULONG)]


def safe(s):
    return (s or '').replace('\n', ' ').encode('unicode_escape').decode('ascii')[:160]


def find_window(substr):
    for w in auto.GetRootControl().GetChildren():
        if substr.lower() in (w.Name or '').lower():
            return w
    return None


def cmd_windows():
    for w in auto.GetRootControl().GetChildren():
        try:
            if w.Name:
                print(f'{w.ControlTypeName}|{safe(w.ClassName)}|{safe(w.Name)}|{w.BoundingRectangle}')
        except Exception:
            pass


def cmd_shot(substr, out):
    from PIL import Image
    w = find_window(substr)
    if not w:
        print('window not found:', substr); sys.exit(3)
    hwnd = w.NativeWindowHandle
    r = w.BoundingRectangle
    wd, ht = r.width(), r.height()
    hwndDC = u32.GetWindowDC(hwnd)
    mfcDC = g32.CreateCompatibleDC(hwndDC)
    bmp = g32.CreateCompatibleBitmap(hwndDC, wd, ht)
    g32.SelectObject(mfcDC, bmp)
    ok = u32.PrintWindow(hwnd, mfcDC, 2)  # PW_RENDERFULLCONTENT
    class _BIH(ctypes.Structure):
        _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG),
                    ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD),
                    ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD),
                    ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG),
                    ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD),
                    ('biClrImportant', wintypes.DWORD)]

    class _BI(ctypes.Structure):
        _fields_ = [('bmiHeader', _BIH), ('bmiColors', wintypes.DWORD * 3)]
    bi = _BI()
    bi.bmiHeader.biSize = ctypes.sizeof(_BIH)
    bi.bmiHeader.biWidth = wd; bi.bmiHeader.biHeight = -ht
    bi.bmiHeader.biPlanes = 1; bi.bmiHeader.biBitCount = 32; bi.bmiHeader.biCompression = 0
    buf = (ctypes.c_byte * (wd * ht * 4))()
    g32.GetDIBits(mfcDC, bmp, 0, ht, buf, ctypes.byref(bi), 0)
    Image.frombuffer('RGBA', (wd, ht), buf, 'raw', 'BGRA', 0, 1).save(out)
    g32.DeleteObject(bmp); g32.DeleteDC(mfcDC); u32.ReleaseDC(hwnd, hwndDC)
    print('saved', out, r, 'pw=', ok)


def cmd_dump(substr, depth=30):
    w = find_window(substr)
    if not w:
        print('window not found:', substr); sys.exit(3)
    kinds = ('EditControl', 'ButtonControl', 'HyperlinkControl',
             'DocumentControl', 'CheckBoxControl', 'ComboBoxControl')

    def walk(c, d):
        if d > depth:
            return
        try:
            if c.ControlTypeName in kinds and (c.Name or c.ControlTypeName == 'EditControl'):
                print(f'{c.ControlTypeName}|{safe(c.Name)}|aid={safe(c.AutomationId)}|{c.BoundingRectangle}')
        except Exception:
            pass
        try:
            for ch in c.GetChildren():
                walk(ch, d + 1)
        except Exception:
            pass
    walk(w, 0)


def cmd_text(substr):
    w = find_window(substr)
    if not w:
        print('window not found:', substr); sys.exit(3)
    parts = []

    def walk(c, d):
        if d > 40:
            return
        try:
            if c.ControlTypeName == 'TextControl' and c.Name:
                parts.append(safe(c.Name))
        except Exception:
            pass
        try:
            for ch in c.GetChildren():
                walk(ch, d + 1)
        except Exception:
            pass
    walk(w, 0)
    print(' | '.join(p for p in parts if p.strip())[:4000])


def cmd_activate(substr):
    w = find_window(substr)
    if not w:
        print('window not found:', substr); sys.exit(3)
    hwnd = w.NativeWindowHandle
    u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    u32.SetForegroundWindow(hwnd)
    print('activated', safe(w.Name))


def cmd_click(x, y):
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    flags = (ctypes.c_ulong * 1)()
    u32.mouse_event(0x0002, 0, 0, 0, flags)  # LEFTDOWN
    u32.mouse_event(0x0004, 0, 0, 0, flags)  # LEFTUP
    print('clicked', x, y)


def cmd_type(text):
    auto.SendKeys('{DECIMAL}'.join('')) if False else None
    auto.SendKeys(text, interval=0.02)
    print('typed', len(text), 'chars')


def cmd_key(key):
    auto.SendKeys(key, interval=0.02)
    print('key', key)


def cmd_wait_title(substr, secs=30):
    t0 = time.time()
    while time.time() - t0 < float(secs):
        if find_window(substr):
            print('found'); return
        time.sleep(1)
    print('timeout'); sys.exit(4)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'windows'
    if cmd == 'windows':       cmd_windows()
    elif cmd == 'shot':        cmd_shot(sys.argv[2], sys.argv[3])
    elif cmd == 'dump':        cmd_dump(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 30)
    elif cmd == 'text':        cmd_text(sys.argv[2])
    elif cmd == 'activate':    cmd_activate(sys.argv[2])
    elif cmd == 'click':       cmd_click(sys.argv[2], sys.argv[3])
    elif cmd == 'type':        cmd_type(sys.argv[2])
    elif cmd == 'key':         cmd_key(sys.argv[2])
    elif cmd == 'wait-title':  cmd_wait_title(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else 30)
    else:                      print('unknown cmd', cmd); sys.exit(2)
