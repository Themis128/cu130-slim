# Web-search reliability followup — 2026-12-12

Owner asked that the midday incident cluster be addressed via web search. The
search validated the local diagnoses and produced two small structural fixes.

## Threads/Edge PWA blank renderer

Findings:
- Microsoft/community Threads-on-Windows guidance consistently isolates blank
  or stuck-loading Threads pages with a private/extension-free browser test,
  then stale Threads/Instagram site data or blocking extensions.
- Edge PWA blank-screen reports include a stale-service-worker/first-paint
  class where the page is blank until refreshed; one XenForo operations thread
  proved this with a cache-busting query and service-worker cleanup.
- React hydration incidents are a real extension-interference class: Microsoft
  Editor and grammar/password-manager extensions can mutate DOM before React
  hydration, producing React errors and sometimes a client-render fallback or
  broken page. This supports keeping extension-free launch as a fallback, but
  not as proof that one specific extension was the culprit.

Action: `threads_pwa_engage.py` now sends one Shift+F5 hard reload before
process restart when the Threads window exists but no feed/nav DOM reaches
UIA. Microsoft/Chrome PWA documentation notes that normal F5 can remain
service-worker-controlled, while hard reload bypasses the service worker for
that load. This is the least-invasive repair: it touches neither cookies nor
login state. If the surface stays blank, the existing dedicated-process
normal restart then extension-free restart ladder remains unchanged.

## Cloudflare R2 backend_error noise

Findings:
- Cloudflare R2 docs classify 10001 `InternalError` as retry-the-request and
  10043 `ServiceUnavailable` as retry with exponential backoff; 10054
  client-disconnect is also network/retry class.
- R2 troubleshooting says repeated 5xx can reflect request-rate/capacity
  pressure and recommends retrying while reducing concurrency/coordinating
  clients.

Action: media-integrity object probing now retries transient unavailable
backend probes only for the background sweep path (`retry_unavailable=True`)
with two small jittered backoff delays. Interactive upload verification keeps
fail-fast behavior so user-facing latency is not multiplied during an outage.
Unit coverage verifies both retry and fail-fast behavior.

## Python report regex

Python's official `re` docs confirm `\s` is equivalent to `[\t\n\r\f\v]` plus
Unicode whitespace in str patterns. The home-ops report-watch fix to `[ \t]+`
was therefore the correct minimal correction: it prevents a count at the end
of one line from pairing with `failed`/`stale` on the next line while still
allowing normal spaces/tabs inside the real summary.

## Docker Compose / WSL2 DNS wave

Docker Compose documentation confirms service-name discovery is expected on
the compose network; Docker Desktop/WSL issue reports show DNS/service-name
resolution regressions are platform/network failures, not application-code
failures. Therefore the midday compose/DNS/restart-wave cluster remains a
mesh/host-platform incident class. No app-code patch is indicated.

## Publish quality-gate timeout

Production LLM reliability guidance agrees with the merged PR #3711 shape:
bound each attempt inside a remaining deadline, classify transient vs
deterministic failures, avoid unbounded retry amplification, and use explicit
fallback policy. It also adds a caution: fallback/degraded output should still
pass the same semantic validation where possible. SocialAuto's publish gate is
deliberately fail-open for infrastructure timeout, so this remains a policy
tradeoff to review if semantic regressions appear; do not silently weaken the
gate further.


## Windows process-exit verification

The first live blank-renderer exercise exposed a `pid-still-alive` restart
failure. Microsoft process docs explain why the original probe was wrong: a
process object remains valid until every open handle closes, so successfully
opening the PID does not prove the process is running. `GetExitCodeProcess`
returns `STILL_ACTIVE` (259) only while it is executing. The restart path now
uses that API and logs taskkill return details instead of discarding them.


## Forced-refresh shortcut correction

Follow-up documentation review found the stronger keyboard lane: Microsoft
Edge lists `Ctrl+F5` or `Ctrl+Shift+R` as hard refresh, while Chromium/Workbox
service-worker guidance names `Ctrl+Shift+R` on Windows as the keyboard forced
refresh that bypasses both HTTP cache and the active service worker for that
one navigation. `Shift+F5` is mentioned by secondary/MDN material, but the
driver now uses the vendor-documented `Ctrl+Shift+R` form. The uiautomation
project's own examples confirm `{Ctrl}{Shift}r` means the chord, not separate
key taps.
