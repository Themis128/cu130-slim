# phone-launcher-ops

Safe Samsung One UI home-screen management on the Galaxy S22+ over ADB —
the executable layer for the launcher mechanics verified 2026-12-06
(docs/phone-galaxy-s22-architecture.md §8b). Use when organizing home
screens: placing apps, removing shortcuts, deleting sparse/empty pages,
or inventorying the layout. Pair with `phone-ui-automation` (golden rules)
— this skill's CLI already enforces them internally.

## The one rule that matters

**Never drag icons across pages.** Cross-page drags are unreliable and
dangerous (silent folder creation on occupied cells, gutter-drops spawning
new pages). The canonical placement lane is the drawer's **Add to Home** —
One UI drops the icon into the first free grid slot, exact and zero-risk.

## Tool: scripts/phone_launcher.py

```bash
cd ~/cu130-slim/.devin/skills/phone-launcher-ops/scripts

python3 phone_launcher.py focus-check             # launcher foreground? (pre-flight)
python3 phone_launcher.py inventory               # per-page icon/widget map (JSON)
python3 phone_launcher.py add-to-home "Windows App"
python3 phone_launcher.py remove-from-home "Windows App"
python3 phone_launcher.py trash-empty-pages       # conservative: fully-blank pages only
```

Battle-tested live 2026-12-06: full remove→re-add round-trip on Windows App
restored it to its exact original slot (666,836 dense row-3).

## Behavior contracts (read before extending)

- **focus-check** is the pre-flight gate — refuse to drive when the launcher
  is not foreground (a human may be using the phone). `assert_launcher()`
  is enforced inside every mutating subcommand.
- **remove-from-home** operates on the CURRENTLY VISIBLE page only — it
  deliberately does NOT press HOME (that jumps to the default page).
  Navigate first, then run. It reads the menu dump before tapping:
  "Uninstall" sits adjacent to "Remove" — the tool verifies geometry and
  backs out rather than risk an uninstall.
- **add-to-home** presses HOME first (needs a clean launcher base), opens
  the drawer, uses the bottom Search bar, long-presses the result, taps
  "Add to Home". Landing slot = first free grid cell in page order —
  verify with a screenshot or `inventory` after.
- **inventory / trash-empty-pages** enter edit mode by long-pressing
  verified-empty wallpaper at y≈1930 (the band between the bottom widget
  and the dock — empty on both pages). Spots in icon rows are NEVER used:
  a long-press on an icon opens its Select/Remove/Uninstall popup. If a
  popup opens anyway, the tool backs out before retrying.
- Post-mutation verification waits ≥3s — the launcher animates removals
  and early uiautomator dumps read the stale tree (verified false-negative).

## Known caveats

- Inventory scans past the last page can leak a background app's a11y
  nodes into the final position entry (the swipe off the "+" ghost exits
  overview). Treat the last entry with suspicion if it looks alien.
- Page navigation by swipe is unreliable when widgets eat the gesture —
  use the top empty band (y≈270) or empty rows as swipe lanes, and verify
  the page by signature icons after every swipe. Page ORDER is
  non-intuitive: dense work page is RIGHT of the widgets page.
- `input motionevent` chained across shells does NOT drive drags — don't
  add drag support back; use Add-to-Home reshuffles instead.

## Connectivity

Targets `100.84.31.85:5555` (tailnet, tcpip-pinned). If disconnected:
`adb connect 100.84.31.85:5555`. Full recovery runbook (mDNS/TLS/USB lanes):
docs/phone-galaxy-s22-architecture.md §8.
