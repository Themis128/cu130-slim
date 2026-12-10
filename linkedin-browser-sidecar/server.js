/**
 * LinkedIn Browser Automation Sidecar
 *
 * REST API that drives a persistent Playwright browser session for LinkedIn.
 * Supports BOTH personal profiles and Company/Organization pages.
 *
 * Personal profile endpoints:
 *   GET  /health
 *   POST /session              — set storage state (cookies + localStorage)
 *   GET  /session              — check if session is alive
 *   GET  /profile              — read full personal profile (name, headline, about, experience, education, skills)
 *   POST /profile/headline     — update headline
 *   POST /profile/about        — update About section
 *   POST /profile/cover        — upload cover/background photo
 *   POST /profile/picture      — upload profile photo (with crop handling)
 *   POST /profile/website      — update website in contact info
 *   POST /profile/location     — update location
 *   POST /profile/experience   — add a work experience entry
 *   POST /profile/education    — add an education entry
 *   POST /profile/skills       — add a skill
 *   GET  /profile/cookies      — export current session cookies
 *
 * Company page endpoints:
 *   GET  /company/:vanity      — read company page info
 *   POST /company/:vanity/about    — update company About
 *   POST /company/:vanity/website  — update company website
 *   POST /company/:vanity/industry — update company industry
 *   POST /company/:vanity/specialties — update company specialties
 *   POST /company/:vanity/logo     — upload company logo
 *   POST /company/:vanity/cover    — upload company cover photo
 *
 * Debug endpoints:
 *   GET  /screenshot           — capture current page as PNG
 *   GET  /debug/page-text      — get page body text
 *   GET  /debug/form-html      — list all inputs/buttons on the page
 *   GET  /debug/html?text=X    — get raw HTML around a text match
 *   GET  /debug/buttons        — list all visible buttons/links with text
 *   GET  /debug/screenshot     — full-page screenshot as PNG
 *   POST /debug/navigate       — navigate to a URL (for debugging)
 *   POST /debug/eval           — evaluate JavaScript in the page
 *   GET  /debug/all-cookies    — export ALL context cookies (httpOnly, cross-domain)
 *                                ?domain=linkedin.com to filter by domain
 *
 * Session is injected via POST /session with a Playwright storage_state
 * JSON (cookies + origins) or a cookies dict. Sessions are persisted to
 * /data/li-session.json and restored on container restart.
 */

import express from "express";
import rateLimit from "express-rate-limit";
import { chromium } from "patchright";
import dns from "node:dns/promises";
import net from "node:net";
import os from "node:os";
import fs from "fs";
import path from "path";
import {
  createCrashTracker,
  pageNeedsRecovery,
  resolveRecoveryState,
} from "./session-recovery.js";

const PORT = process.env.LINKEDIN_SIDECAR_PORT || 9225;

// ── Browser lifecycle ─────────────────────────────────────────────────────

let browser = null;
let context = null;
let page = null;
// Set while a long browser flow (newsletter publish) owns the shared
// page. Session probes must not navigate away mid-flow — a /feed/ goto
// kills the in-flight editor (observed 2026-12-10: publish died when a
// health check yanked the tab to /feed/ and /messaging/).
let flowInFlight = false;
const crashTracker = createCrashTracker();
let storageState = null;

// Persistent-profile mode: run inside a real Chrome user-data dir on the
// /data volume instead of an ephemeral context seeded from li-session.json.
// LinkedIn binds li_at to the minting browser's fingerprint — an ephemeral
// context means every boot is a NEW fingerprint replaying a transplanted
// token, which reads as session hijacking and gets the token revoked
// (observed: 3 mints killed in one night, ~40min TTL each). A persistent
// profile mints AND exercises sessions under one stable identity.
// LINKEDIN_PERSISTENT_PROFILE=0 reverts to the legacy ephemeral mode.
const PERSISTENT_PROFILE = process.env.LINKEDIN_PERSISTENT_PROFILE !== "0";
const USER_DATA_DIR =
  process.env.LINKEDIN_USER_DATA_DIR || "/data/chrome-profile";

/** Coerce cookie values to strings; quote JSESSIONID ajax: values LinkedIn expects. */
function sanitizeCookieValue(name, value) {
  let v = value;
  if (v && typeof v === "object") {
    // Common mistake: nested {value: '...'} from flattened exports
    if (typeof v.value === "string") v = v.value;
    else v = JSON.stringify(v);
  }
  v = String(v ?? "");
  if (name === "JSESSIONID" && v.startsWith("ajax:") && !v.startsWith('"')) {
    v = `"${v}"`;
  }
  return v;
}

function sanitizeStorageState(state) {
  if (!state || typeof state !== "object") return state;
  const cookies = Array.isArray(state.cookies) ? state.cookies : [];
  return {
    ...state,
    cookies: cookies
      .filter((c) => c && typeof c.name === "string")
      .map((c) => ({
        ...c,
        value: sanitizeCookieValue(c.name, c.value),
        domain: c.domain || ".linkedin.com",
        path: c.path || "/",
      })),
  };
}

// Chromium's Singleton{Lock,Cookie,Socket} entries in USER_DATA_DIR are
// symlinks to "<hostname>-<pid>" naming the owning browser process. A
// container restart or recreate orphans them and the next
// launchPersistentContext refuses with "profile appears to be in use"
// (2026-12-07 incident: stale lock from dead container pid 188 wedged every
// heal lane). Clear an entry only when its recorded owner is provably
// gone — foreign hostname (previous container incarnation) or a dead /
// non-chrome pid. A live chrome pid means a real second instance: keep
// the lock and let the launch fail honestly.
function clearStaleSingletonLocks() {
  const selfHost = os.hostname();
  for (const name of [
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
  ]) {
    const p = path.join(USER_DATA_DIR, name);
    let target = null;
    let stale = false;
    try {
      target = fs.readlinkSync(p);
      const m = target.match(/^(.*)-(\d+)$/);
      if (!m) continue; // unparseable — cannot prove stale, leave it
      if (m[1] !== selfHost) {
        stale = true; // owner lived in a previous container incarnation
      } else {
        const pid = Number(m[2]);
        try {
          process.kill(pid, 0);
          const comm = fs
            .readFileSync(`/proc/${pid}/comm`, "utf-8")
            .trim()
            .toLowerCase();
          stale = !comm.startsWith("chrom");
        } catch (e) {
          stale = e.code !== "EPERM"; // ESRCH → dead owner; EPERM → alive
        }
      }
    } catch (_) {
      continue; // missing or not a symlink — nothing to clear
    }
    if (!stale) continue;
    try {
      fs.unlinkSync(p);
      agentLog("H-LAUNCH", "clearStaleSingletonLocks", "cleared stale profile lock", {
        name,
        target,
      });
    } catch (_) {}
  }
}

function buildLaunchOpts() {
  const proxyServer = process.env.LINKEDIN_PROXY || process.env.PROXY_URL || "";
  const opts = {
    // Headed mode under Xvfb (see Dockerfile CMD). Headless Chromium is
    // fingerprinted hard by LinkedIn — the article editor boot-looped on a
    // skeleton page for hours while a headed-under-xvfb run booted it fine.
    // Reference: github.com/xtea/auto-linkedin (patchright + headed Chrome).
    headless: false,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      // Do NOT stack --disable-* stealth flags (AutomationControlled,
      // site-isolation off, WebGL off, images off…): the flag set itself is
      // a fingerprint anomaly vs real Chrome and LinkedIn serves a skeleton
      // page. Patchright handles automation stealth at the binary level.
      "--disable-infobars",
      "--window-size=1920,1080",
    ],
  };
  if (PERSISTENT_PROFILE) {
    // Profile-stability flags for a reused user-data dir — no stealth
    // implications, they just suppress first-run/restore-bubble surfaces.
    opts.args.push(
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-session-crashed-bubble",
    );
  }
  if (proxyServer) {
    opts.proxy = { server: proxyServer };
    agentLog("H-H", "buildLaunchOpts", "launching with proxy", {
      proxy: proxyServer.replace(/:\/\/.*/, "://***"),
    });
  }
  return opts;
}

async function openContext(launchOpts = null, fresh = false) {
  const ctxOptions = {
    viewport: { width: 1920, height: 1080 },
    userAgent:
      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    locale: "en-US",
    timezoneId: "Europe/Athens",
    extraHTTPHeaders: { "Accept-Language": "en-US,en;q=0.9" },
    permissions: ["notifications"],
  };

  if (PERSISTENT_PROFILE) {
    clearStaleSingletonLocks();
    // launchPersistentContext returns the context directly — cookies,
    // IndexedDB and fingerprint seeds all live in USER_DATA_DIR on the
    // /data volume and survive container restarts. li-session.json stays
    // the human-managed backup, not the session store.
    context = await chromium.launchPersistentContext(USER_DATA_DIR, {
      ...(launchOpts || buildLaunchOpts()),
      ...ctxOptions,
    });
    browser = context.browser();
    if (storageState && (storageState.cookies || []).length) {
      // Adopt an injected/restored storageState into the profile — the
      // POST /session transplant lane and one-time migration both land
      // here. Afterwards the profile itself is the session store.
      try {
        await context.addCookies(
          sanitizeStorageState(storageState).cookies || [],
        );
      } catch (_) {}
      storageState = null;
    }
    if (fresh) {
      // handleLogin needs a cookie-free surface or a live session's li_at
      // makes /login redirect to /feed/ and loop.
      try {
        await context.clearCookies();
      } catch (_) {}
    }
    page = context.pages()[0] || (await context.newPage());
  } else {
    if (storageState) {
      // Always sanitize before Playwright — cookie values must be strings.
      ctxOptions.storageState = sanitizeStorageState(storageState);
    }
    context = await browser.newContext(ctxOptions);
    page = await context.newPage();
  }

  await context.addInitScript(
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})",
  );
  // NOTE: no context.route() interception here — CDP Fetch interception
  // leaks to LinkedIn's bot detection (pages boot to an empty skeleton).
  wirePage(page);
  // LinkedIn opens some surfaces (article/newsletter editor links) via
  // target=_blank. Track popups so `page` always points at the newest tab.
  context.on("page", (p) => {
    agentLog("H-POP", "context.page", "popup became active page", {
      url: p.url(),
    });
    page = p;
    wirePage(p);
  });
}

function wirePage(p) {
  // A crashed target makes every later call throw "Target crashed" —
  // flag that page (per page, not globally) so ensureBrowser recreates the context on the next request
  // instead of hanging the wedge forever.
  p.on("crash", () => {
    crashTracker.mark(p);
    agentLog("H-CRASH", "page.crash", "page target crashed", {
      url: (() => {
        try {
          return p.url();
        } catch (_) {
          return "?";
        }
      })(),
    });
  });
  if (process.env.LINKEDIN_DEBUG_CONSOLE === "1") {
    p.on("pageerror", (e) =>
      console.log("[pageerror]", String(e && e.message).slice(0, 300)),
    );
    p.on("console", (m) => {
      if (m.type() === "error" || m.type() === "warning") {
        console.log("[console." + m.type() + "]", m.text().slice(0, 300));
      }
    });
    p.on("requestfailed", (r) =>
      console.log(
        "[reqfail]",
        r.url().slice(0, 140),
        r.failure() && r.failure().errorText,
      ),
    );
    p.on("response", (r) => {
      const s = r.status();
      if (s >= 400 && s !== 404) {
        console.log("[resp" + s + "]", r.url().slice(0, 160));
      }
    });
  }
}

async function ensureBrowser(fresh = false) {
  if (browser && browser.isConnected()) {
    if (!pageNeedsRecovery(page, crashTracker)) return;
    // Browser process is alive but the page is wedged — recreate only the
    // context+page instead of reporting healthy-but-hung forever.
    agentLog("H-REC", "ensureBrowser", "page crashed/closed — recreating context", {});
    // Rebuild with the freshest cookies (live context, then saved file),
    // not the storageState loaded at startup — LinkedIn rotates cookies.
    const { state, source } = await resolveRecoveryState({
      context,
      readSaved: readSavedStorageState,
      current: storageState,
    });
    if (state) storageState = sanitizeStorageState(state);
    agentLog("H-REC", "ensureBrowser", "recovery session source", { source });
    try {
      await context.close();
    } catch (_) {}
    context = null;
    page = null;
    if (PERSISTENT_PROFILE) browser = null; // context close stops the browser
    await openContext(null, fresh);
    return;
  }

  // Try to load a saved session if we don't have one in memory.
  // `fresh` skips this — handleLogin needs a cookie-free context or the
  // flagged session's li_at makes /login redirect to /feed/ and loop.
  if (!storageState && !fresh) {
    await loadSavedSession();
  }

  const launchOpts = buildLaunchOpts();
  if (!PERSISTENT_PROFILE) {
    browser = await chromium.launch(launchOpts);
  }

  await openContext(launchOpts, fresh);
}

async function closeBrowser() {
  if (browser) {
    await browser.close().catch(() => {});
    browser = null;
    context = null;
    page = null;
  }
}

/** Best-effort wait for page to settle (LinkedIn has long-polling). */
async function settle(timeout = 20000) {
  try {
    await page.waitForLoadState("networkidle", { timeout });
  } catch (_) {}
  await page.waitForTimeout(1500);
}

/** Dismiss cookie consent / auth wall dialogs if present. */
async function dismissDialogs() {
  // LinkedIn cookie consent dialog
  for (const sel of [
    "button#artdeco-global-toast-action-primary",
    'button[data-tracking-control-name="public_profile_contextual-sign-in"]',
    'button:has-text("Accept")',
    'button:has-text("Reject")',
    'button:has-text("Got it")',
    'button:has-text("Sign in")',
    'div[role="dialog"] button:has-text("Accept cookies")',
    'div[role="dialog"] button:has-text("Reject all")',
    'div[role="dialog"] button:has-text("Allow all")',
    'div[role="dialog"] button[data-tracking-control-name="public_profile_contextual-sign-in"]',
  ]) {
    try {
      const btn = page.locator(sel).first();
      if (await btn.isVisible({ timeout: 2000 })) {
        await btn.click();
        await page.waitForTimeout(1500);
      }
    } catch (_) {}
  }
}

/** Debug instrumentation hook — no-op in production.
 * Kept so call sites stay valid without a live debug ingest endpoint. */
function agentLog(hypothesisId, location, message, data = {}) {
  void hypothesisId;
  void location;
  void message;
  void data;
}

/** Global LinkedIn rate-limit circuit breaker (persisted under /data). */
const RATE_LIMIT_FILE = path.join(
  path.dirname(process.env.SESSION_FILE || "/data/li-session.json"),
  "rate-limit.json",
);
const RATE_LIMIT_COOLDOWN_MS = Number(
  process.env.LINKEDIN_RATE_LIMIT_COOLDOWN_MS || 6 * 60 * 60 * 1000,
);
// Ambiguous redirect loops (recovery nav didn't resolve to a live page or a
// login bounce) are usually transient — a shorter cooldown lets the early
// probe self-heal within the hour instead of benching the account for 6h.
const RATE_LIMIT_REDIRECT_LOOP_COOLDOWN_MS = Number(
  process.env.LINKEDIN_REDIRECT_LOOP_COOLDOWN_MS || 60 * 60 * 1000,
);

function readRateLimitState() {
  try {
    if (!fs.existsSync(RATE_LIMIT_FILE)) return null;
    return JSON.parse(fs.readFileSync(RATE_LIMIT_FILE, "utf-8"));
  } catch (_) {
    return null;
  }
}

function tripRateLimit(reason, cooldownMs = RATE_LIMIT_COOLDOWN_MS) {
  const until = Date.now() + cooldownMs;
  const state = {
    until,
    reason: String(reason || "").slice(0, 300),
    trippedAt: Date.now(),
  };
  try {
    fs.writeFileSync(RATE_LIMIT_FILE, JSON.stringify(state));
  } catch (_) {}
  agentLog("H-F", "tripRateLimit", "circuit opened", {
    until,
    reason: state.reason,
    cooldownMs,
  });
  return state;
}

const RATE_LIMIT_HISTORY_FILE = path.join(
  path.dirname(process.env.SESSION_FILE || "/data/li-session.json"),
  "rate-limit-history.json",
);

function clearRateLimit() {
  try {
    const prev = readRateLimitState();
    if (prev && prev.until) {
      // Persist when the cooldown ended so callers can warm up gradually
      // instead of jumping straight back to full volume.
      fs.writeFileSync(
        RATE_LIMIT_HISTORY_FILE,
        JSON.stringify({ endedAt: Date.now(), until: prev.until, reason: prev.reason || "" }),
      );
    }
    fs.unlinkSync(RATE_LIMIT_FILE);
  } catch (_) {}
  agentLog("H-F", "clearRateLimit", "circuit closed", {});
}

function assertNotRateLimited(action) {
  const state = readRateLimitState();
  if (!state || !state.until) return;
  if (Date.now() >= state.until) {
    clearRateLimit();
    return;
  }
  const err = new Error(
    `LinkedIn circuit open until ${new Date(state.until).toISOString()} (${state.reason || "rate-limited"}); skipped ${action}`,
  );
  err.code = "RATE_LIMITED";
  err.status = 429;
  err.until = state.until;
  throw err;
}

/**
 * Early-recovery probe: LinkedIn temp restrictions often lift before our
 * flat cooldown expires. Once >70% of the cooldown has elapsed we fire ONE
 * gentle feed navigation; a healthy response closes the circuit early.
 * A failed probe leaves `until` untouched (no re-trip, no extension) and
 * sets probeSent so we never hammer a still-restricted account.
 */
let probeInFlight = false;
function maybeProbeRateLimit() {
  const state = readRateLimitState();
  if (!state || !state.until || state.probeSent || probeInFlight) return;
  const elapsed = Date.now() - (state.trippedAt || state.until - RATE_LIMIT_COOLDOWN_MS);
  if (elapsed < RATE_LIMIT_COOLDOWN_MS * 0.7) return;
  probeInFlight = true;
  (async () => {
    try {
      fs.writeFileSync(RATE_LIMIT_FILE, JSON.stringify({ ...state, probeSent: true }));
      // Hold the page lock — a raw goto here racing a long in-page evaluate
      // (voyager send sequence) destroys its execution context.
      await withPageLock(async () => {
        await ensureBrowser();
        const resp = await page.goto("https://www.linkedin.com/feed/", {
          waitUntil: "domcontentloaded",
          timeout: 60000,
        });
        const status = resp ? resp.status() : 0;
        const url = page.url();
        const healthy =
          status === 200 &&
          isLinkedInPageUrl(url) &&
          !url.includes("/login") &&
          !url.includes("/checkpoint") &&
          !url.includes("authwall") &&
          (await page.evaluate(() => document.documentElement.outerHTML.length).catch(() => 0)) > 5000;
        if (healthy) {
          clearRateLimit();
          agentLog("H-F", "rateLimitProbe", "circuit closed early — probe healthy", { status, url: url.slice(0, 120) });
        } else {
          agentLog("H-F", "rateLimitProbe", "probe unhealthy — cooldown continues", { status, url: url.slice(0, 120) });
        }
      });
    } catch (err) {
      agentLog("H-F", "rateLimitProbe", "probe error — cooldown continues", { error: String(err && err.message || err).slice(0, 200) });
    } finally {
      probeInFlight = false;
    }
  })();
}
setInterval(maybeProbeRateLimit, 5 * 60 * 1000).unref();

/** True when the document is a blank/error shell (rate-limit / redirect failure). */
function isBlankDocument() {
  try {
    const url = page.url();
    if (url.startsWith("chrome-error://") || url === "about:blank") return true;
  } catch (_) {
    return true;
  }
  return false;
}

/** True when the current page is a LinkedIn throttle/error shell. */
async function isThrottledPage() {
  try {
    if (isBlankDocument()) return true;
    const text = await page
      .evaluate(() =>
        document.body ? document.body.innerText.slice(0, 2000) : "",
      )
      .catch(() => "");
    return /HTTP ERROR 429|too many requests|unusual activity|try again later/i.test(
      text || "",
    );
  } catch (_) {
    return false;
  }
}

/** Open the rate-limit circuit and throw the standard circuit-open error. */
async function assertNotThrottled(action) {
  if (!(await isThrottledPage())) return;
  tripRateLimit("publish_page_throttled", RATE_LIMIT_REDIRECT_LOOP_COOLDOWN_MS);
  assertNotRateLimited(action);
}

/**
 * Navigate with redirect-loop recovery and HTTP status awareness.
 * Throws on 429 / blank documents so callers do not treat rate-limits as login.
 */
let _navChain = Promise.resolve();

async function navigate(url, timeout = 60000) {
  // Serialize all navigations — concurrent page.goto races cause
  // "Navigation is interrupted by another navigation".
  const run = async () => {
    assertNotRateLimited(`navigate ${url}`);
    await ensureBrowser();
    let lastErr = null;
    let recoveryLanding = null;
    const attempts = [
      { waitUntil: "domcontentloaded", timeout },
      { waitUntil: "commit", timeout: Math.min(timeout, 30000) },
    ];

    for (const opts of attempts) {
      try {
        const resp = await page.goto(url, opts);
        const status = resp ? resp.status() : 0;
        agentLog("H-A", "navigate", "goto result", {
          url,
          finalUrl: page.url(),
          status,
          waitUntil: opts.waitUntil,
        });
        if (status === 429) {
          tripRateLimit("http_429");
          const err = new Error(
            `LinkedIn rate-limited (HTTP 429) navigating to ${url}`,
          );
          err.code = "RATE_LIMITED";
          err.status = 429;
          throw err;
        }
        if (status >= 400 && status !== 0) {
          agentLog("H-A", "navigate", "HTTP error status", { url, status });
        }
        await settle();
        await dismissDialogs();
        if (isBlankDocument()) {
          const err = new Error(
            `Blank/error document after navigate to ${url}`,
          );
          err.code = "BLANK_PAGE";
          throw err;
        }
        // Detect empty LinkedIn shells (429 often returns empty HTML with 200/opaque)
        const htmlLen = await page
          .evaluate(() => document.documentElement.outerHTML.length)
          .catch(() => 0);
        const textLen = await page
          .evaluate(
            () =>
              ((document.body && document.body.innerText) || "").trim().length,
          )
          .catch(() => 0);
        agentLog("H-A", "navigate", "document sizes", {
          url: page.url(),
          htmlLen,
          textLen,
          status,
        });
        if (htmlLen < 200 && textLen === 0) {
          tripRateLimit("empty_document");
          const err = new Error(
            `Empty LinkedIn document (htmlLen=${htmlLen}) — likely rate-limited or blocked`,
          );
          err.code = "RATE_LIMITED";
          err.status = status || 429;
          throw err;
        }
        return resp;
      } catch (err) {
        lastErr = err;
        if (err.code === "RATE_LIMITED" || err.status === 429) throw err;
        if (err.message && err.message.includes("ERR_TOO_MANY_REDIRECTS")) {
          agentLog("H-B", "navigate", "redirect loop; trying recovery", {
            url,
            attempt: opts.waitUntil,
          });
          try {
            await page.goto("https://www.linkedin.com/feed/", {
              waitUntil: "commit",
              timeout: 20000,
            });
            await page.waitForTimeout(1500);
            recoveryLanding = page.url();
          } catch (_) {
            recoveryLanding = null;
          }
          continue;
        }
        if (
          err.message &&
          err.message.includes("interrupted by another navigation")
        ) {
          agentLog("H-E", "navigate", "interrupted; retrying", {
            url,
            attempt: opts.waitUntil,
          });
          await page.waitForTimeout(1000);
          continue;
        }
        if (
          err.message &&
          err.message.includes("ERR_HTTP_RESPONSE_CODE_FAILURE")
        ) {
          // Chrome surfaces LinkedIn HTTP error statuses (429/403 shells)
          // as ERR_HTTP_RESPONSE_CODE_FAILURE with no response object, so
          // the status checks above never see them. Treat as a throttle and
          // open the circuit so queued work self-schedules past the cooldown
          // instead of burning attempts on fast rejects.
          tripRateLimit(
            "navigation_http_error",
            RATE_LIMIT_REDIRECT_LOOP_COOLDOWN_MS,
          );
          assertNotRateLimited(`navigate ${url}`);
        }
        throw err;
      }
    }
    // LinkedIn often answers rate-limits / soft blocks with redirect loops.
    if (
      lastErr &&
      lastErr.message &&
      lastErr.message.includes("ERR_TOO_MANY_REDIRECTS")
    ) {
      // Classify by where the last /feed/ recovery nav landed:
      //  - a healthy linkedin.com page → session is alive; the loop was
      //    transient or URL-scoped. Fail as a retryable error WITHOUT
      //    tripping the circuit — the caller's normal backoff handles it.
      //  - login/checkpoint/authwall → stored session is dead; long
      //    circuit (feed is unusable) + the reason tells the session
      //    healer to run credential re-login, which clears the circuit.
      //  - recovery nav itself failed → ambiguous; keep the circuit but
      //    with the shorter redirect-loop cooldown so a false trip
      //    self-heals within the hour.
      const landing = recoveryLanding || "";
      const deadSession =
        landing.includes("/login") ||
        landing.includes("/checkpoint") ||
        landing.includes("authwall") ||
        landing.includes("/uas/");
      if (landing && isLinkedInPageUrl(landing) && !deadSession) {
        const err = new Error(
          `LinkedIn redirect loop (transient — session alive) navigating to ${url}`,
          { cause: lastErr },
        );
        err.code = "REDIRECT_LOOP";
        throw err;
      }
      if (deadSession) {
        tripRateLimit("redirect_loop_session_dead");
      } else {
        tripRateLimit("redirect_loop", RATE_LIMIT_REDIRECT_LOOP_COOLDOWN_MS);
      }
      const err = new Error(
        `LinkedIn redirect loop (${deadSession ? "session dead — re-login required" : "likely rate-limited"}) navigating to ${url}`,
        { cause: lastErr },
      );
      err.code = "RATE_LIMITED";
      err.status = 429;
      throw err;
    }
    throw lastErr || new Error(`Failed to navigate to ${url}`);
  };

  const next = _navChain.then(run, run);
  _navChain = next.catch(() => {});
  return next;
}

// Serialize NON-navigation page work (long in-page evaluates like the
// voyager send sequence) against navigations. A page.goto landing mid-
// evaluate destroys the execution context — the intermittent
// "Execution context was destroyed" SEND_ERROR class. Anything that
// navigates or evaluates for more than a trivial read should hold this
// chain. Never call navigate() inside the locked fn — it chains onto the
// same mutex and would deadlock.
function withPageLock(fn) {
  const run = async () => fn();
  const next = _navChain.then(run, run);
  _navChain = next.catch(() => {});
  return next;
}

// Retry once when a full-document navigation (LinkedIn-initiated redirect,
// authwall bounce) destroys the execution context mid-evaluate. Callers
// must make the retry idempotent — for voyager writes that means a stable
// originToken, which LinkedIn dedupes server-side.
async function _withCtxRetry(run) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      return await withPageLock(run);
    } catch (e) {
      const msg = String((e && e.message) || e);
      if (attempt === 0 && /Execution context was destroyed/i.test(msg)) {
        agentLog("H-G", "ctxRetry", "execution context destroyed — retrying once", {});
        continue;
      }
      throw e;
    }
  }
  throw new Error("unreachable: ctx retry loop");
}

const MAX_TEMP_FILE_BYTES = 50 * 1024 * 1024; // match express.json 50mb limit
const TEMP_ROOT = path.join(
  path.dirname(process.env.SESSION_FILE || "/data/li-session.json"),
  "tmp",
);

/** Save a debug screenshot into a private mkdtemp dir; returns the path. */
function saveDebugScreenshot(shot, prefix = "debug") {
  fs.mkdirSync(TEMP_ROOT, { recursive: true, mode: 0o700 });
  const dir = fs.mkdtempSync(path.join(TEMP_ROOT, `${prefix}-`));
  fs.chmodSync(dir, 0o700);
  const p = path.join(dir, "shot.png");
  fs.writeFileSync(p, shot, { mode: 0o600 });
  return p;
}

// ── SSRF guard for caller-supplied media URLs ────────────────────────────
// Media items may carry {url} instead of base64 (large video). The sidecar
// fetches those server-side, so the URL must be proven public: http(s)
// only, no loopback/private/link-local/metadata hosts or IPs — checked on
// the literal AND every DNS answer (rebinding-safe at fetch time is out of
// scope; this kills the obvious internal-target class).

const PRIVATE_HOSTNAMES = new Set([
  "localhost",
  "metadata.google.internal",
  "instance-data",
]);
const PRIVATE_HOST_SUFFIXES = [
  ".localhost",
  ".local",
  ".internal",
  ".lan",
  ".home",
  ".corp",
  ".home.arpa",
];

function isPrivateIPv4(ip) {
  const p = ip.split(".").map(Number);
  if (p.length !== 4 || p.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
    return true; // unparseable → treat as private
  }
  const [a, b] = p;
  return (
    a === 0 ||
    a === 10 ||
    a === 127 ||
    (a === 169 && b === 254) || // link-local + cloud metadata
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    (a === 100 && b >= 64 && b <= 127) || // CGNAT
    (a === 198 && (b === 18 || b === 19)) || // benchmark
    a >= 224 // multicast + reserved
  );
}

function isPrivateIPv6(ip) {
  const s = ip.toLowerCase();
  if (s === "::1" || s === "::") return true;
  if (s.startsWith("fc") || s.startsWith("fd")) return true; // ULA fc00::/7
  if (/^fe[89ab]/.test(s)) return true; // link-local fe80::/10
  // IPv4-mapped ::ffff:a.b.c.d
  const m = s.match(/::ffff:(\d+\.\d+\.\d+\.\d+)$/);
  if (m) return isPrivateIPv4(m[1]);
  return false;
}

function isPrivateIp(ip) {
  const v = net.isIP(ip);
  if (v === 4) return isPrivateIPv4(ip);
  if (v === 6) return isPrivateIPv6(ip);
  return true;
}

async function assertPublicMediaUrl(rawUrl) {
  let u;
  try {
    u = new URL(rawUrl);
  } catch {
    throw new Error("media url is not a valid URL");
  }
  if (u.protocol !== "https:" && u.protocol !== "http:") {
    throw new Error(`media url scheme not allowed: ${u.protocol}`);
  }
  const host = u.hostname.toLowerCase();
  if (
    PRIVATE_HOSTNAMES.has(host) ||
    PRIVATE_HOST_SUFFIXES.some((s) => host.endsWith(s))
  ) {
    throw new Error(`media url host not allowed: ${host}`);
  }
  // IP literal → check directly; hostname → resolve and check every answer.
  const literal = net.isIP(host) ? host : null;
  const addresses = literal
    ? [literal]
    : (await dns.lookup(host, { all: true, verbatim: true })).map((a) => a.address);
  if (!addresses.length || addresses.some(isPrivateIp)) {
    throw new Error(`media url resolves to a non-public address: ${host}`);
  }
  return u.toString();
}

/** Save a Buffer to a private temp file under /data (mkdtemp + mode 0o600). */
function bufferToTempFile(buffer, filename) {
  if (!Buffer.isBuffer(buffer)) {
    throw new Error("Expected a Buffer");
  }
  if (buffer.length > MAX_TEMP_FILE_BYTES) {
    throw new Error("Upload exceeds maximum allowed size");
  }
  let ext = path.extname(filename || "") || ".jpg";
  if (!/^\.[A-Za-z0-9]{1,8}$/.test(ext)) {
    ext = ".bin";
  }
  fs.mkdirSync(TEMP_ROOT, { recursive: true, mode: 0o700 });
  const dir = fs.mkdtempSync(path.join(TEMP_ROOT, "li-sidecar-"));
  fs.chmodSync(dir, 0o700);
  const tmp = path.join(dir, `upload${ext}`);
  // Copy into a fresh buffer so only length-validated bytes are written.
  const safe = Buffer.alloc(buffer.length);
  buffer.copy(safe);
  fs.writeFileSync(tmp, safe, { mode: 0o600 });
  return tmp;
}

/** Remove a temp file created by bufferToTempFile and its private directory. */
function cleanupTempFile(tmpPath) {
  if (!tmpPath) return;
  try {
    fs.unlinkSync(tmpPath);
  } catch (_) {}
  try {
    const dir = path.dirname(tmpPath);
    if (path.basename(dir).startsWith("li-sidecar-")) {
      fs.rmdirSync(dir);
    }
  } catch (_) {}
}

/** Click the first visible element matching a selector. */
async function clickFirst(selector, timeout = 10000) {
  const loc = page.locator(selector).first();
  await loc.waitFor({ state: "visible", timeout });
  await loc.click();
  return loc;
}

/** Find and click a Save button in a dialog or page. */
async function clickSave() {
  for (const sel of [
    'div[role="dialog"] button:has-text("Save")',
    'button[type="submit"]:has-text("Save")',
    'button:has-text("Save")',
  ]) {
    const btn = page.locator(sel).first();
    if (await btn.isVisible().catch(() => false)) {
      await btn.click();
      await settle();
      return true;
    }
  }
  return false;
}

// ── Robust selector framework ──────────────────────────────────────────────

/**
 * Try multiple selector strategies in order and return the first visible element.
 * Each strategy is a Playwright selector string. Makes the sidecar resilient
 * to LinkedIn layout changes.
 */
async function findElement(selectors, opts = {}) {
  const { timeout = 3000, visible = true } = opts;
  for (const sel of selectors) {
    try {
      const loc = page.locator(sel).first();
      if (visible) {
        if (await loc.isVisible({ timeout }).catch(() => false)) {
          return loc;
        }
      } else {
        if ((await loc.count()) > 0) {
          return loc;
        }
      }
    } catch (_) {}
  }
  return null;
}

/**
 * Find and click the first visible element from a list of selectors.
 * Includes retry logic — tries each selector, then waits and retries.
 */
async function findAndClick(selectors, opts = {}) {
  const { retries = 2, settleMs = 1500 } = opts;
  for (let attempt = 0; attempt <= retries; attempt++) {
    const el = await findElement(selectors, { timeout: 3000 });
    if (el) {
      await el.click().catch(() => {});
      await page.waitForTimeout(settleMs);
      return true;
    }
    if (attempt < retries) await page.waitForTimeout(2000);
  }
  return false;
}

/**
 * Find a textarea or contenteditable input inside a dialog or page.
 */
async function findTextInput(opts = {}) {
  const { scope = "any", label = null } = opts;
  const dialogScope = scope === "dialog" ? 'div[role="dialog"] ' : "";
  const strategies = [];
  if (label) {
    strategies.push(
      `${dialogScope}textarea[aria-label*="${label}"]:visible`,
      `${dialogScope}textarea[placeholder*="${label}"]:visible`,
      `${dialogScope}input[aria-label*="${label}"]:visible`,
      `${dialogScope}input[placeholder*="${label}"]:visible`,
    );
  }
  strategies.push(
    `${dialogScope}textarea:visible`,
    `${dialogScope}[contenteditable="true"]:visible`,
    `${dialogScope}input[type="text"]:visible`,
  );
  return findElement(strategies, { timeout: 2000 });
}

/**
 * Navigate to a URL with redirect-loop handling, settle, dismiss dialogs,
 * and verify login. Returns true if logged in.
 */
async function navigateAndCheck(url) {
  await ensureBrowser();
  await navigate(url, 60000);
  return await isLoggedInStrict();
}

/** True only for linkedin.com or a subdomain (not evillinkedin.com). */
function isLinkedInCookieDomain(domain) {
  if (!domain) return false;
  const d = String(domain).replace(/^\./, "").toLowerCase();
  return d === "linkedin.com" || d.endsWith(".linkedin.com");
}

/** True only when the page URL host is linkedin.com or a subdomain. */
function isLinkedInPageUrl(urlStr) {
  try {
    const host = new URL(urlStr).hostname.toLowerCase();
    return host === "linkedin.com" || host.endsWith(".linkedin.com");
  } catch (_) {
    return false;
  }
}

/** Check if we're logged in by looking at the current URL. */
function isLoggedIn() {
  const url = page.url();
  if (!isLinkedInPageUrl(url)) return false;
  if (
    url.includes("/login") ||
    url.includes("/checkpoint") ||
    url.includes("authwall")
  )
    return false;
  if (url.startsWith("chrome-error://") || url === "about:blank") return false;
  return true;
}

/** Async login check that also rejects blank/rate-limited shells. */
async function isLoggedInStrict() {
  if (!isLoggedIn()) return false;
  const htmlLen = await page
    .evaluate(() => document.documentElement.outerHTML.length)
    .catch(() => 0);
  const textLen = await page
    .evaluate(
      () => ((document.body && document.body.innerText) || "").trim().length,
    )
    .catch(() => 0);
  agentLog("H-C", "isLoggedInStrict", "content check", {
    url: page.url(),
    htmlLen,
    textLen,
  });
  return htmlLen >= 200 || textLen > 0;
}

/**
 * Resolve the user's profile vanity URL from the feed page.
 * This avoids the redirect loop on /in/me/ by finding the actual profile URL.
 */
async function resolveProfileUrl() {
  await ensureBrowser();
  // Navigate to feed first
  try {
    await page.goto("https://www.linkedin.com/feed/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
  } catch (err) {
    if (err.message.includes("ERR_TOO_MANY_REDIRECTS")) {
      await page.goto("https://www.linkedin.com/", {
        waitUntil: "commit",
        timeout: 30000,
      });
    } else {
      throw err;
    }
  }
  await settle();
  await dismissDialogs();
  if (!isLoggedIn()) return null;

  // Method 1: Click the "View Profile" link or the profile avatar
  try {
    const profileLink = await findElement(
      [
        'a[href*="/in/"]',
        'button[aria-label*="View Profile"]',
        'a:has-text("View Profile")',
      ],
      { timeout: 5000 },
    );
    if (profileLink) {
      const href = await profileLink.getAttribute("href").catch(() => null);
      if (href && href.includes("/in/")) {
        return href.startsWith("http")
          ? href
          : "https://www.linkedin.com" + href;
      }
      // Click it and read the URL
      await profileLink.click().catch(() => {});
      await page.waitForTimeout(3000);
      if (page.url().includes("/in/")) {
        return page.url();
      }
    }
  } catch (_) {}

  // Method 2: Navigate to /in/me/ with redirect handling
  try {
    await page.goto("https://www.linkedin.com/in/me/", {
      waitUntil: "commit",
      timeout: 30000,
    });
    await page.waitForTimeout(5000);
    await settle();
    if (page.url().includes("/in/") && !page.url().includes("/in/me")) {
      return page.url();
    }
  } catch (_) {}

  // Method 3: Use the global nav profile dropdown
  try {
    const navProfile = await findElement(
      [
        'button[aria-label*="Profile"]',
        'a[aria-label*="Profile"]',
        'button[data-control-name="nav.settings_profile"]',
      ],
      { timeout: 3000 },
    );
    if (navProfile) {
      await navProfile.click().catch(() => {});
      await page.waitForTimeout(3000);
      if (page.url().includes("/in/")) {
        return page.url();
      }
    }
  } catch (_) {}

  return null;
}

/**
 * Extract text from the page body, split into trimmed lines.
 */
async function getPageLines() {
  const text = await page.innerText("body").catch(() => "");
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l);
}

// ── Session persistence ────────────────────────────────────────────────────

const SESSION_FILE = process.env.SESSION_FILE || "/data/li-session.json";

async function saveSession() {
  try {
    if (!context) return;
    const state = await context.storageState();
    const cookies = await context.cookies();
    fs.writeFileSync(
      SESSION_FILE,
      JSON.stringify({ storageState: state, cookies, savedAt: Date.now() }),
    );
  } catch (_) {}
}

function readSavedStorageState() {
  try {
    if (!fs.existsSync(SESSION_FILE)) return null;
    const data = JSON.parse(fs.readFileSync(SESSION_FILE, "utf-8"));
    return data.storageState || null;
  } catch (_) {
    return null;
  }
}

async function loadSavedSession() {
  const saved = readSavedStorageState();
  if (saved) {
    storageState = sanitizeStorageState(saved);
    return true;
  }
  return false;
}

async function exportCookies() {
  if (!context) return {};
  const cookies = await context.cookies();
  const result = {};
  for (const c of cookies) {
    if (isLinkedInCookieDomain(c.domain)) {
      result[c.name] = c.value;
    }
  }
  return result;
}

// ── API: Session ───────────────────────────────────────────────────────────

async function handleSetSession(req, res) {
  const { storage_state, cookies, verify } = req.body;
  if (!storage_state && !cookies) {
    return res
      .status(400)
      .json({ error: "storage_state or cookies is required" });
  }
  // If cookies dict is provided, build a storage_state from it
  if (cookies && !storage_state) {
    const cookieList = Object.entries(cookies).map(([name, value]) => ({
      name,
      value: sanitizeCookieValue(name, value),
      domain: ".linkedin.com",
      path: "/",
    }));
    storageState = { cookies: cookieList, origins: [] };
  } else {
    storageState = sanitizeStorageState(storage_state);
  }
  agentLog("H-D", "handleSetSession", "session applied", {
    cookieCount: (storageState.cookies || []).length,
    verify: verify !== false,
  });
  await closeBrowser();
  await ensureBrowser();
  // verify=false: inject cookies only (for cooldown / offline restore). Default verifies via feed.
  if (verify === false) {
    await saveSession();
    return res.json({
      status: "ok",
      logged_in: null,
      verified: false,
      url: null,
    });
  }
  try {
    await navigateAndCheck("https://www.linkedin.com/feed/");
    const loggedIn = await isLoggedInStrict();
    if (loggedIn) await saveSession();
    res.json({
      status: "ok",
      logged_in: loggedIn,
      verified: true,
      url: page.url(),
    });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res.status(status).json({
      error: err.message,
      code: err.code || "SESSION_ERROR",
      logged_in: false,
    });
  }
}

async function handleCheckSession(req, res) {
  try {
    await ensureBrowser();
    if (flowInFlight) {
      // Non-destructive check: li_at cookie presence only. Navigating to
      // /feed/ here would destroy whatever flow owns the page.
      const cookies = await context.cookies("https://www.linkedin.com").catch(() => []);
      const loggedIn = cookies.some((c) => c.name === "li_at");
      res.json({ status: "ok", logged_in: loggedIn, url: page.url(), busy: true });
      return;
    }
    const loggedIn = await navigateAndCheck("https://www.linkedin.com/feed/");
    // Push-approved 2FA logins complete after handleLogin has already
    // returned — persist the freshly-approved cookies here or they're
    // lost on the next browser close.
    if (loggedIn) await saveSession();
    res.json({ status: "ok", logged_in: loggedIn, url: page.url() });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    agentLog("H-A", "handleCheckSession", "error", {
      error: String(err.message || err).slice(0, 300),
      code: err.code || null,
    });
    res.status(status).json({
      error: err.message,
      code: err.code || "SESSION_ERROR",
      logged_in: false,
    });
  }
}

// ── API: Login (username + password) ───────────────────────────────────────

async function handleLogin(req, res) {
  const { username, password, verification_code } = req.body;
  if (!username || !password) {
    return res
      .status(400)
      .json({ error: "username and password are required" });
  }
  try {
    // Login is allowed even while the feed/messaging circuit is open —
    // LinkedIn /login still returns 200; only the flagged session is blocked.
    clearRateLimit();
    await closeBrowser();
    // Start clean (no flagged cookies) for a fresh login.
    storageState = null;
    await ensureBrowser(true);
    await page.goto("https://www.linkedin.com/login", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissDialogs();
    agentLog("H-G", "handleLogin", "login page loaded", {
      url: page.url(),
      status: 0,
    });

    // Wait for the login form to render (LinkedIn uses JS to render inputs)
    try {
      await page.waitForSelector('input#username, input[name="session_key"]', {
        timeout: 15000,
      });
    } catch (_) {
      // Remembered-profile landings render a "Sign in with email"
      // interstitial with no username field — click through to the form.
      const inter = page.locator(
        'button:has-text("Sign in with email"), a:has-text("Sign in with email")',
      );
      if ((await inter.count()) > 0) {
        try {
          await inter.first().click({ timeout: 5000 });
          await page.waitForSelector(
            'input#username, input[name="session_key"]',
            { timeout: 10000 },
          );
        } catch (_) {}
      } else {
        // Try alternative selectors
        await page.waitForTimeout(3000);
      }
    }

    // Fill login form — LinkedIn renders duplicate inputs (hidden + visible)
    // The visible inputs are always the second set, so use nth(1).
    // Remembered-profile sessions can render a password-only form: fill
    // whatever exists and only 404 when neither field rendered.
    const passInputs = page.locator('input[type="password"]');
    const passCount = await passInputs.count();
    const emailInputs = page.locator('input[type="email"]');
    const emailCount = await emailInputs.count();
    if (emailCount === 0 && passCount === 0) {
      return res
        .status(404)
        .json({ error: "Could not find login inputs on LinkedIn login page" });
    }
    if (emailCount > 0) {
      const emailInput =
        emailCount >= 2 ? emailInputs.nth(1) : emailInputs.first();
      await emailInput.click({ timeout: 5000 });
      await emailInput.fill(username, { timeout: 5000 });
    }
    if (passCount === 0) {
      return res.status(404).json({
        error: "Could not find password input on LinkedIn login page",
      });
    }
    const passInput = passCount >= 2 ? passInputs.nth(1) : passInputs.first();
    await passInput.click({ timeout: 5000 });
    await passInput.fill(password, { timeout: 5000 });

    // Submit — find the visible "Sign in" button (LinkedIn renders duplicates)
    const submitBtns = page.locator(
      'button[type="submit"], button:has-text("Sign in"), button:has-text("Σύνδεση"), button:has-text("Anmelden"), button:has-text("Connexion")',
    );
    const submitCount = await submitBtns.count();
    let submitBtn = null;
    const exactSubmitTexts = new Set([
      "sign in",
      "σύνδεση",
      "anmelden",
      "connexion",
    ]);
    for (let i = 0; i < submitCount; i++) {
      const candidate = submitBtns.nth(i);
      if (!(await candidate.isVisible().catch(() => false))) continue;
      const label = ((await candidate.innerText().catch(() => "")) || "")
        .trim()
        .toLowerCase();
      if (exactSubmitTexts.has(label)) {
        submitBtn = candidate;
        break;
      }
    }
    if (!submitBtn) {
      for (let i = submitCount - 1; i >= 0; i--) {
        const candidate = submitBtns.nth(i);
        if (await candidate.isVisible().catch(() => false)) {
          submitBtn = candidate;
          break;
        }
      }
    }
    if (submitBtn) {
      try {
        await submitBtn.click({ timeout: 5000 });
      } catch (_) {
        await passInput.press("Enter");
      }
    } else {
      await passInput.press("Enter");
    }

    // Wait for navigation
    await page.waitForTimeout(8000);

    const currentUrl = page.url();

    // Check for 2FA / checkpoint
    if (
      currentUrl.includes("/checkpoint") ||
      currentUrl.includes("/two-factor")
    ) {
      if (verification_code) {
        const codeInput = page
          .locator(
            'input#pin, input[name="pin"], input[autocomplete="one-time-code"]',
          )
          .first();
        if ((await codeInput.count()) > 0) {
          await codeInput.fill(verification_code);
          const verifyBtn = page
            .locator(
              'button#reset-password-submit-button, button:has-text("Verify")',
            )
            .first();
          if ((await verifyBtn.count()) > 0) {
            await verifyBtn.click();
          } else {
            await codeInput.press("Enter");
          }
          await page.waitForTimeout(5000);
          if (
            !page.url().includes("/login") &&
            !page.url().includes("/checkpoint")
          ) {
            storageState = await context.storageState();
            await saveSession();
            res.json({
              status: "ok",
              logged_in: true,
              storage_state: storageState,
            });
          } else {
            res.json({
              status: "ok",
              logged_in: false,
              two_factor_required: true,
              message: "2FA code rejected",
            });
          }
        } else {
          res.json({
            status: "ok",
            logged_in: false,
            two_factor_required: true,
            message: "2FA required but no code input found",
          });
        }
      } else {
        res.json({
          status: "ok",
          logged_in: false,
          two_factor_required: true,
          message:
            "LinkedIn 2FA / verification required. Provide verification_code and retry.",
        });
      }
      return;
    }

    // Check if login succeeded
    if (!currentUrl.includes("/login") && !currentUrl.includes("/checkpoint")) {
      storageState = await context.storageState();
      await saveSession();
      res.json({ status: "ok", logged_in: true, storage_state: storageState });
    } else {
      let errorMsg = "LinkedIn login failed";
      try {
        const errorEl = page
          .locator(
            "div[role='alert'], .form-error, #error-for-username, #error-for-password",
          )
          .first();
        if ((await errorEl.count()) > 0) {
          errorMsg = await errorEl.innerText();
        }
      } catch (_) {}
      res.json({
        status: "ok",
        logged_in: false,
        message: errorMsg,
        url: currentUrl,
      });
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── Two-phase login (security-check method select + SMS/email 2FA) ──────
// POST /login/start submits credentials, walks LinkedIn's "quick security
// check" interstitial (choose SMS/email → send code) and stops on the PIN
// page with the browser kept alive. POST /login/verify submits the code on
// that same page; POST /login/cancel tears it down. The single-shot
// /login cannot express this: every call rebuilds a fresh context, so a
// code sent in phase 1 would be challenged again in phase 2.

let pendingLogin = false;

const PIN_SELECTOR =
  'input#pin, input[name="pin"], input[autocomplete="one-time-code"], input[inputmode="numeric"]';

// Modern LinkedIn login inputs can be React-rendered without stable name
// attributes. Keep the semantic fallbacks aligned with the current public
// automation implementations instead of relying only on input[type=email].
const LOGIN_EMAIL_SELECTOR = [
  'input#username',
  'input[name="session_key"]:not([type="hidden"])',
  'input[autocomplete~="username" i]',
  'input[inputmode="email" i]',
  'input[type="email"]',
  'input[aria-label*="email" i]',
  'input[aria-label*="phone" i]',
  'input[placeholder*="email" i]',
  'input[placeholder*="phone" i]',
].join(', ');
const LOGIN_PASSWORD_SELECTOR = [
  'input#password',
  'input[name="session_password"]:not([type="hidden"])',
  'input[type="password"]',
  'input[autocomplete~="current-password" i]',
  'input[aria-label*="password" i]',
  'input[placeholder*="password" i]',
].join(', ');

async function loginPageRememberedProfile() {
  // LinkedIn's persistent profile can render a "Welcome back" account
  // chooser before the credential form. The old filler then typed into
  // hidden/zero-size inputs and reported a generic failure. Move through
  // the chooser explicitly to the credential form.
  try {
    const text = (await page.locator('body').innerText()).slice(0, 4000);
    if (!/welcome back|sign in using another account|choose an account|use another account/i.test(text)) {
      return false;
    }
    const other = page
      .locator(
        'a:has-text("Sign in using another account"), button:has-text("Sign in using another account"), [role="button"]:has-text("Sign in using another account"), a:has-text("use another account"), button:has-text("use another account"), a:has-text("Other account"), button:has-text("Other account")',
      )
      .first();
    if ((await other.count()) > 0) {
      await other.click({ timeout: 5000 }).catch(() => {});
      await page.waitForTimeout(2500);
      await dismissDialogs().catch(() => {});
      return true;
    }
  } catch (_) {}
  return false;
}

async function loginPagePinVisible() {
  try {
    const loc = page.locator(PIN_SELECTOR);
    if ((await loc.count()) === 0) return false;
    return await loc.first().isVisible().catch(() => false);
  } catch (_) {
    return false;
  }
}

// Device-approval challenge: "Check the LinkedIn app — we sent a
// notification to your signed-in devices / tap Yes". No PIN input, no
// radios — just a wait wall with a "verify another way" escape hatch.
// Detect it and click through to the method-select page so the SMS/email
// code lane can run instead of waiting for a manual phone tap.
async function loginPageDeviceApproval() {
  try {
    const text = (await page.locator("body").innerText()).slice(0, 4000);
    const isApproval =
      /quick security check|check (the |your )?linkedin app|sent a notification|tap yes|approve.{0,20}(sign.?in|login)|γρήγορος έλεγχος ασφαλείας|εφαρμογ.{0,15}linkedin|ειδοποιήσ/i.test(
        text,
      );
    if (!isApproval) return false;
    const alt = page
      .locator(
        'a:has-text("verify another way"), a:has-text("Verify another way"), button:has-text("verify another way"), a:has-text("try another way"), a:has-text("another way"), a:has-text("Άλλος τρόπος"), button:has-text("Άλλο τρόπο")',
      )
      .first();
    if ((await alt.count()) === 0) return true; // wall without escape — wait for manual tap
    await alt.click({ timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(2500);
    return true;
  } catch (_) {
    return false;
  }
}

// The security-check page renders a radio group (email vs SMS) plus a
// send-code button, all under /login/ — URL checks alone can't see it.
async function loginPageMethodSelect() {
  try {
    const radios = page.locator('input[type="radio"]');
    if ((await radios.count()) < 2) return false;
    const sendBtn = page.locator(
      'button:has-text("code"), button:has-text("κωδικ"), button:has-text("Send"), button:has-text("Αποστολή")',
    );
    return (await sendBtn.count()) > 0;
  } catch (_) {
    return false;
  }
}

async function chooseVerificationMethod(method) {
  // method: "sms" (default) | "email" | "any". Match the option label —
  // LinkedIn renders masked destinations (t***@gmail.com, ***7838).
  const want =
    method === "email"
      ? /e-?mail|@|ταχυδρ|ηλ/i
      : method === "sms"
        ? /sms|text|μήνυμα|κινητ|τηλεφών|\*{2,}\d{4}/i
        : /./;
  const radios = page.locator('input[type="radio"]');
  const n = await radios.count();
  for (let i = 0; i < n; i++) {
    const radio = radios.nth(i);
    const id = await radio.getAttribute("id").catch(() => null);
    let labelText = "";
    if (id) {
      labelText = await page
        .locator(`label[for="${id}"]`)
        .innerText()
        .catch(() => "");
    }
    if (!labelText) {
      // LinkedIn's security-check radios have no <label for>; the option
      // text sits a few ancestors up (React Aria pattern). Climb until a
      // container yields text, but stop before a wrapper holding multiple
      // radios — that would mix both options into one string.
      labelText = await radio
        .evaluate((el) => {
          let node = el.parentElement;
          for (let i = 0; i < 6 && node; i++) {
            const radiosInside = node.querySelectorAll
              ? node.querySelectorAll('input[type="radio"]').length
              : 99;
            if (radiosInside > 1) break;
            const text = (node.innerText || "").trim();
            if (text) return text.slice(0, 160);
            node = node.parentElement;
          }
          return "";
        })
        .catch(() => "");
    }
    if (want.test(labelText)) {
      const label = id ? page.locator(`label[for="${id}"]`) : null;
      if (label && (await label.count()) > 0) {
        await label.first().click({ timeout: 5000 }).catch(() => radio.click({ timeout: 5000 }));
      } else {
        await radio.click({ timeout: 5000 }).catch(async () => {
          // last resort: click the option's text container
          await radio
            .evaluate((el) => {
              let node = el.parentElement;
              for (let i = 0; i < 6 && node; i++) {
                const radiosInside = node.querySelectorAll
                  ? node.querySelectorAll('input[type="radio"]').length
                  : 99;
                if (radiosInside > 1) break;
                if ((node.innerText || "").trim()) {
                  node.click();
                  return;
                }
                node = node.parentElement;
              }
            })
            .catch(() => {});
        });
      }
      return labelText.slice(0, 80);
    }
  }
  return null;
}

async function clickSendCodeButton() {
  const btn = page
    .locator(
      'button:has-text("κωδικ"), button:has-text("code"), button:has-text("Send"), button:has-text("Αποστολή")',
    )
    .first();
  if ((await btn.count()) > 0) {
    await btn.click({ timeout: 5000 }).catch(async () => {
      await page.keyboard.press("Enter");
    });
    return true;
  }
  return false;
}

async function submitPinCode(code) {
  const input = page.locator(PIN_SELECTOR).first();
  if ((await input.count()) === 0) return false;
  await input.click({ timeout: 5000 }).catch(() => {});
  await input.fill(String(code), { timeout: 5000 });
  const verifyBtn = page
    .locator(
      'button:has-text("επαλήθευση"), button:has-text("Verify"), button:has-text("verify"), button[type="submit"], button:has-text("Υποβολή"), button:has-text("Submit")',
    )
    .first();
  if ((await verifyBtn.count()) > 0) {
    await verifyBtn.click({ timeout: 5000 }).catch(() => input.press("Enter"));
  } else {
    await input.press("Enter");
  }
  return true;
}

function loginUrlIndicatesSuccess(url) {
  return !url.includes("/login") && !url.includes("/checkpoint");
}

async function handleLoginStart(req, res) {
  const { username, password, method } = req.body || {};
  if (!username || !password) {
    return res
      .status(400)
      .json({ error: "username and password are required" });
  }
  try {
    clearRateLimit();
    pendingLogin = false;
    await closeBrowser();
    storageState = null;
    await ensureBrowser(true);
    await page.goto("https://www.linkedin.com/login", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissDialogs();
    for (let i = 0; i < 3; i++) {
      if (!(await loginPageRememberedProfile())) break;
    }

    const emailInputs = page.locator(LOGIN_EMAIL_SELECTOR);
    const emailCount = await emailInputs.count();
    let emailInput = emailInputs.first();
    for (let i = 0; i < emailCount; i++) {
      if (await emailInputs.nth(i).isVisible().catch(() => false)) {
        emailInput = emailInputs.nth(i);
        break;
      }
    }
    if (emailCount === 0) {
      return res
        .status(404)
        .json({ error: "Could not find email input on LinkedIn login page" });
    }
    await emailInput.click({ timeout: 5000 });
    await emailInput.fill(username, { timeout: 5000 });
    const passInputs = page.locator(LOGIN_PASSWORD_SELECTOR);
    const passCount = await passInputs.count();
    let passInput = passInputs.first();
    for (let i = 0; i < passCount; i++) {
      if (await passInputs.nth(i).isVisible().catch(() => false)) {
        passInput = passInputs.nth(i);
        break;
      }
    }
    if (passCount === 0) {
      return res.status(404).json({
        error: "Could not find password input on LinkedIn login page",
      });
    }
    await passInput.click({ timeout: 5000 });
    await passInput.fill(password, { timeout: 5000 });
    const submitBtns = page.locator(
      'button[type="submit"], button:has-text("Sign in"), button:has-text("Σύνδεση"), button:has-text("Anmelden"), button:has-text("Connexion")',
    );
    const submitCount = await submitBtns.count();
    const submitBtn =
      submitCount >= 2 ? submitBtns.nth(submitCount - 1) : submitBtns.first();
    if (submitCount > 0) {
      try {
        await submitBtn.click({ timeout: 5000 });
      } catch (_) {
        await passInput.press("Enter");
      }
    } else {
      await passInput.press("Enter");
    }
    await page.waitForTimeout(8000);

    // Walk the post-submit stages: success → PIN entry → method select.
    // The security-check page can take ~30s to render after submit.
    for (let i = 0; i < 12; i++) {
      const url = page.url();
      if (loginUrlIndicatesSuccess(url)) {
        storageState = await context.storageState();
        await saveSession();
        pendingLogin = false;
        return res.json({
          status: "ok",
          stage: "done",
          logged_in: true,
          storage_state: storageState,
        });
      }
      if (await loginPagePinVisible()) {
        pendingLogin = true;
        return res.json({
          status: "ok",
          stage: "enter_code",
          two_factor_required: true,
          logged_in: false,
          message: "Verification code sent — POST /login/verify with the code.",
        });
      }
      // Device-approval wall: click "verify another way" → next iteration
      // picks up the method-select or PIN page it morphs into.
      if (await loginPageDeviceApproval()) {
        agentLog("H-L", "loginStart", "device-approval wall — trying alt method");
        continue;
      }
      if (await loginPageMethodSelect()) {
        const chosen = await chooseVerificationMethod(method || "sms");
        agentLog("H-L", "loginStart", "method select", { chosen });
        await page.waitForTimeout(800);
        await clickSendCodeButton();
        await page.waitForTimeout(6000);
        continue;
      }
      await page.waitForTimeout(3000);
    }

    // Final classification for the caller.
    const url = page.url();
    if (await loginPageDeviceApproval()) {
      // 2026-12-10: keep browser alive on this wall — agents drive /debug/*
      // against the live challenge page (reCAPTCHA "quick security check"
      // vs real device-approval are indistinguishable by stage name alone).
      pendingLogin = true;
      let dom_text = "";
      try { dom_text = await page.evaluate(() => document.body.innerText.slice(0, 4000)); } catch (_) {}
      return res.json({
        status: "ok",
        stage: "device_approval",
        logged_in: false,
        keep_open: true,
        dom_text: dom_text,
        message: "LinkedIn sign-in approval required — browser kept open for /debug/* drive",
        url,
      });
    }
    // Checkpoint/captcha walls aren't credential failures — report them as
    // their own stage so heal lanes log a human gate instead of a generic
    // "login failed" (observed 2026-12-07: stage=failed masked the wall).
    if (/\/checkpoint|\/captcha|authwall/i.test(url)) {
      pendingLogin = false;
      await closeBrowser().catch(() => {});
      return res.json({
        status: "ok",
        stage: "checkpoint",
        logged_in: false,
        message: "LinkedIn checkpoint/captcha wall — human gate",
        url,
      });
    }
    if (await loginPagePinVisible()) {
      pendingLogin = true;
      return res.json({
        status: "ok",
        stage: "enter_code",
        two_factor_required: true,
        logged_in: false,
      });
    }
    let errorMsg = "LinkedIn login failed";
    try {
      const errorEl = page
        .locator(
          "div[role='alert'], .form-error, #error-for-username, #error-for-password",
        )
        .first();
      if ((await errorEl.count()) > 0) errorMsg = await errorEl.innerText();
    } catch (_) {}
    pendingLogin = false;
    await closeBrowser().catch(() => {});
    res.json({
      status: "ok",
      stage: "failed",
      logged_in: false,
      message: errorMsg,
      url,
    });
  } catch (err) {
    pendingLogin = false;
    res.status(500).json({ error: err.message });
  }
}

async function handleLoginVerify(req, res) {
  const { code } = req.body || {};
  if (!code) {
    return res.status(400).json({ error: "code is required" });
  }
  if (!pendingLogin || !page) {
    return res.status(409).json({
      error: "no pending login — call POST /login/start first",
    });
  }
  try {
    const filled = await submitPinCode(code);
    if (!filled) {
      return res.status(409).json({
        error: "PIN input not found — login flow may have expired",
      });
    }
    await page.waitForTimeout(8000);
    const url = page.url();
    if (loginUrlIndicatesSuccess(url) && !(await loginPagePinVisible())) {
      storageState = await context.storageState();
      await saveSession();
      pendingLogin = false;
      return res.json({
        status: "ok",
        stage: "done",
        logged_in: true,
        storage_state: storageState,
      });
    }
    let errorMsg = "Verification code rejected or login still pending";
    try {
      const errorEl = page
        .locator("div[role='alert'], .form-error, .artdeco-inline-feedback__message")
        .first();
      if ((await errorEl.count()) > 0) errorMsg = await errorEl.innerText();
    } catch (_) {}
    res.json({
      status: "ok",
      stage: "enter_code",
      logged_in: false,
      two_factor_required: true,
      message: errorMsg,
      url,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handleLoginCancel(req, res) {
  pendingLogin = false;
  await closeBrowser().catch(() => {});
  res.json({ status: "ok", cancelled: true });
}

// ── API: Personal profile read ─────────────────────────────────────────────

async function handleReadProfile(req, res) {
  try {
    await ensureBrowser();

    // Fix redirect loop: resolve the actual profile URL instead of /in/me/
    let profileUrl = null;
    try {
      profileUrl = await resolveProfileUrl();
    } catch (_) {}

    if (!profileUrl) {
      // Fallback: try /in/me/ directly with redirect handling
      try {
        await page.goto("https://www.linkedin.com/in/me/", {
          waitUntil: "commit",
          timeout: 30000,
        });
        await page.waitForTimeout(5000);
        await settle();
        profileUrl = page.url();
      } catch (err) {
        return res
          .status(500)
          .json({ error: `Could not resolve profile URL: ${err.message}` });
      }
    }

    if (!isLoggedIn()) {
      return res
        .status(401)
        .json({ error: "Not logged in to LinkedIn", url: page.url() });
    }

    // Navigate to the profile page (already there from resolveProfileUrl)
    if (page.url() !== profileUrl) {
      await navigateAndCheck(profileUrl);
    }
    await page.waitForTimeout(3000);

    // Scroll down to trigger lazy-loaded sections (About, Experience, etc.)
    for (let i = 0; i < 10; i++) {
      try {
        await page.evaluate(() => window.scrollBy(0, 800));
      } catch (_) {}
      await page.waitForTimeout(500);
    }
    try {
      await page.evaluate(() => window.scrollTo(0, 0));
    } catch (_) {}
    await page.waitForTimeout(1000);

    const result = {
      url: page.url(),
      name: null,
      headline: null,
      about: null,
      location: null,
      website: null,
      experience: [],
      education: [],
      skills: [],
    };

    // Name: LinkedIn profile pages use <a> tags, not <h1>, for the name
    let nameFound = false;
    // Try CSS selectors first
    const nameEl = await findElement(
      [
        "h1.text-heading-xlarge",
        "h1",
        'section[class*="profile"] h1',
        "div.ph5 h1",
      ],
      { timeout: 3000 },
    );
    if (nameEl) {
      const nameText = (await nameEl.innerText()).trim();
      if (
        !nameText.match(/^\d+ notifications?$/) &&
        nameText.length < 100 &&
        !nameText.includes("Skip to")
      ) {
        result.name = nameText.split("\n")[0].trim();
        nameFound = true;
      }
    }
    // Fallback: use page.evaluate to find the name in an <a> tag
    if (!nameFound) {
      try {
        const nameFromEval = await page.evaluate(() => {
          const a = document.querySelector(
            'a[href*="/in/"]:not([href*="/overlay/"]):not([href*="/mynetwork"])',
          );
          if (a) {
            const lines = a.innerText
              .trim()
              .split("\n")
              .filter((l) => l.trim());
            if (lines.length > 0) {
              const name = lines[0].trim();
              if (
                name &&
                !name.includes("Skip to") &&
                name.length < 100 &&
                !name.match(/^\d+ notifications?$/)
              ) {
                return name;
              }
            }
          }
          return null;
        });
        if (nameFromEval) {
          result.name = nameFromEval;
        }
      } catch (_) {}
    }

    // Headline — try CSS selectors, then fallback to eval
    const headlineEl = await findElement(
      [
        "div.text-body-medium",
        "h2.text-body-medium",
        "div.text-body-medium.break-words",
      ],
      { timeout: 3000 },
    );
    if (headlineEl) {
      const headlineText = (await headlineEl.innerText()).trim();
      if (
        headlineText &&
        !headlineText.includes("Skip to") &&
        headlineText.length < 300
      ) {
        result.headline = headlineText;
      }
    } else {
      // Fallback: extract headline from the same <a> tag or adjacent element
      try {
        const headlineFromEval = await page.evaluate(() => {
          const a = document.querySelector(
            'a[href*="/in/"]:not([href*="/overlay/"]):not([href*="/mynetwork"])',
          );
          if (a) {
            const lines = a.innerText
              .trim()
              .split("\n")
              .filter((l) => l.trim());
            // The headline is usually the second line in the <a> tag
            if (lines.length >= 2) {
              const headline = lines[1].trim();
              if (
                headline &&
                !headline.includes("Skip to") &&
                headline.length < 300
              ) {
                return headline;
              }
            }
          }
          // Also try finding a div with the headline text
          const divs = document.querySelectorAll("div");
          for (const d of divs) {
            const t = d.innerText.trim();
            if (
              t.includes("Founder @") ||
              t.includes("| Serverless") ||
              (t.includes("@") &&
                t.includes("|") &&
                t.length < 300 &&
                t.length > 20)
            ) {
              if (!t.includes("Skip to") && !t.includes("notifications")) {
                return t.split("\n")[0].trim();
              }
            }
          }
          return null;
        });
        if (headlineFromEval) {
          result.headline = headlineFromEval;
        }
      } catch (_) {}
    }

    // Location
    const locEl = await findElement(
      [
        ".text-body-small.inline.t-black--light.break-words",
        ".text-body-small.t-black--light.break-words",
        "span.text-body-small",
      ],
      { timeout: 3000 },
    );
    if (locEl) {
      result.location = (await locEl.innerText()).trim();
    }

    // About section
    const aboutSection = page
      .locator("section:has(h2:has-text('About'))")
      .first();
    if ((await aboutSection.count()) > 0) {
      const text = await aboutSection.innerText();
      const lines = text.split("\n");
      const start = lines.indexOf("About") + 1;
      let end = lines.length;
      for (const marker of [
        "Featured",
        "Activity",
        "Experience",
        "Education",
        "Skills",
      ]) {
        const idx = lines.indexOf(marker);
        if (idx > start) end = Math.min(end, idx);
      }
      result.about = lines.slice(start, end).join("\n").trim() || null;
    }

    // Experience section
    try {
      const expSection = page
        .locator("section:has(h2:has-text('Experience'))")
        .first();
      if ((await expSection.count()) > 0) {
        const expItems = await expSection
          .locator(
            'div.display-flex.flex-column.full-width, li, [data-field="experience_item"]',
          )
          .all();
        for (const item of expItems) {
          const itemText = (await item.innerText().catch(() => "")).trim();
          if (!itemText || itemText === "Experience") continue;
          const lines = itemText
            .split("\n")
            .map((l) => l.trim())
            .filter(Boolean);
          if (lines.length < 2) continue;
          // First line is usually the job title, second is the company
          const exp = {
            title: lines[0],
            company: lines[1] || null,
            date_range: null,
            location: null,
            description: null,
          };
          // Look for date patterns (e.g. "2023 - Present", "Jan 2020 - Dec 2022")
          for (const line of lines) {
            if (/\d{4}|Present|Current|·/.test(line) && !exp.date_range) {
              exp.date_range = line;
            }
          }
          // Description is usually the last multi-line block
          if (lines.length > 3) {
            exp.description = lines.slice(3).join(" ");
          }
          result.experience.push(exp);
        }
      }
    } catch (_) {}

    // Education section
    try {
      const eduSection = page
        .locator("section:has(h2:has-text('Education'))")
        .first();
      if ((await eduSection.count()) > 0) {
        const eduItems = await eduSection
          .locator(
            'div.display-flex.flex-column.full-width, li, [data-field="education_item"]',
          )
          .all();
        for (const item of eduItems) {
          const itemText = (await item.innerText().catch(() => "")).trim();
          if (!itemText || itemText === "Education") continue;
          const lines = itemText
            .split("\n")
            .map((l) => l.trim())
            .filter(Boolean);
          if (lines.length < 2) continue;
          const edu = {
            school: lines[0],
            degree: lines[1] || null,
            field_of_study: null,
            date_range: null,
          };
          for (const line of lines) {
            if (/\d{4}/.test(line) && !edu.date_range) {
              edu.date_range = line;
            }
          }
          if (lines.length > 2) {
            edu.field_of_study = lines[2];
          }
          result.education.push(edu);
        }
      }
    } catch (_) {}

    // Skills section
    try {
      const skillSection = page
        .locator("section:has(h2:has-text('Skills'))")
        .first();
      if ((await skillSection.count()) > 0) {
        const skillItems = await skillSection
          .locator(
            'span[aria-hidden="true"], .pv-skill-category-entity__name-text, div.display-flex.align-items-center span',
          )
          .all();
        for (const item of skillItems) {
          const skillText = (await item.innerText().catch(() => "")).trim();
          if (skillText && skillText.length < 80 && skillText !== "Skills") {
            result.skills.push(skillText);
          }
        }
      }
    } catch (_) {}

    // Website (from contact info)
    try {
      const contactBtn = await findElement(
        ['a:has-text("Contact info")', 'button:has-text("Contact info")'],
        { timeout: 3000 },
      );
      if (contactBtn) {
        await contactBtn.click();
        await page.waitForTimeout(2000);
        const websiteEl = page
          .locator('div[role="dialog"] a[href^="http"]')
          .first();
        if (await websiteEl.isVisible().catch(() => false)) {
          result.website = await websiteEl.getAttribute("href");
        }
        await page.keyboard.press("Escape");
        await page.waitForTimeout(500);
      }
    } catch (_) {}

    res.json({ status: "ok", profile: result });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal recent activity (posts + counts) ─────────────────────────

/**
 * Scrape the logged-in member's recent-activity page for post URNs and
 * per-post engagement counts. Member post stats have no LinkedIn API
 * equivalent (ugcPosts FINDER requires the restricted r_member_social
 * scope), so this is the only discovery path for personal accounts.
 */
async function handleProfileActivity(req, res) {
  try {
    await ensureBrowser();

    let profileUrl = null;
    try {
      profileUrl = await resolveProfileUrl();
    } catch (_) {}
    if (!profileUrl) {
      return res
        .status(401)
        .json({ error: "Not logged in to LinkedIn", url: page.url() });
    }

    const base = profileUrl.split("?")[0].replace(/\/+$/, "") + "/";
    let ok = false;
    for (let attempt = 0; attempt < 3 && !ok; attempt++) {
      try {
        ok = await navigateAndCheck(base + "recent-activity/all/");
      } catch (err) {
        // ERR_ABORTED is transient (SPA redirects / aborted beacons).
        if (!String(err.message).includes("ERR_ABORTED")) throw err;
        await page.waitForTimeout(2000);
      }
    }
    if (!ok) {
      return res
        .status(401)
        .json({ error: "Session expired or blank page", url: page.url() });
    }
    await page.waitForTimeout(3000);

    // Scroll to trigger lazy-loaded feed items.
    for (let i = 0; i < 8; i++) {
      try {
        await page.evaluate(() => window.scrollBy(0, 1400));
      } catch (_) {}
      await page.waitForTimeout(700);
    }
    try {
      await page.evaluate(() => window.scrollTo(0, 0));
    } catch (_) {}
    await page.waitForTimeout(500);

    // LinkedIn's SPA re-navigates during hydration — an in-flight evaluate
    // dies with "Execution context was destroyed". Retry on that error.
    const extract = async () => page.evaluate(() => {
      const num = (s) => {
        if (!s) return 0;
        const m = String(s).replace(/,/g, "").match(/[\d.]+/);
        if (!m) return 0;
        let n = parseFloat(m[0]);
        if (/k\b/i.test(s)) n *= 1000;
        if (/m\b/i.test(s)) n *= 1e6;
        return Math.round(n);
      };
      const seen = new Set();
      const posts = [];
      document
        .querySelectorAll(
          '[data-urn*="urn:li:activity"], [data-urn*="urn:li:ugcPost"], [data-urn*="urn:li:share"]',
        )
        .forEach((el) => {
          const urn = el.getAttribute("data-urn");
          if (!urn || seen.has(urn)) return;
          seen.add(urn);
          const pick = (sels) => {
            for (const s of sels) {
              const n = el.querySelector(s);
              if (n) return n.innerText || n.getAttribute("aria-label") || "";
            }
            return "";
          };
          const time = el.querySelector(
            ".update-components-actor__sub-description, .feed-shared-actor__sub-description",
          );
          posts.push({
            urn,
            text: (el.innerText || "").slice(0, 300),
            reactions: num(
              pick([
                ".social-details-social-counts__reactions-count",
                '[data-test-id="social-actions__reaction-count"]',
                'button[aria-label*="reaction"]',
              ]),
            ),
            comments: num(
              pick([
                ".social-details-social-counts__comments",
                'button[aria-label*="comment"]',
              ]),
            ),
            impressions: num(
              pick([
                ".analytics-entry-point .num-views",
                '[aria-label*="impression"]',
                '[aria-label*="view"]',
              ]),
            ),
            posted: time ? time.innerText.trim().slice(0, 40) : null,
          });
        });

      // Current component DOM (2026-10): cards are [role=listitem] inside
      // [data-testid^="ProfileRecentActivityAll"]. No data-urn attributes —
      // URNs live in analytics/permalink hrefs, reaction/comment counts are
      // bare numbers inside their labelled buttons, impressions render as
      // "N impressions" in the analytics strip.
      if (!posts.length) {
        document.querySelectorAll('[role="listitem"]').forEach((el) => {
          let urn = null;
          for (const a of el.querySelectorAll("a[href]")) {
            const m = (a.getAttribute("href") || "").match(
              /urn:li:(?:activity|ugcPost|share|fsd_activity):\d+/,
            );
            if (m) { urn = m[0]; break; }
          }
          if (!urn || seen.has(urn)) return;
          seen.add(urn);
          const btnNum = (sel) => {
            const b = el.querySelector(sel);
            const t = b ? (b.innerText || "").trim() : "";
            const m = t.match(/\d[\d,]*/);
            return m ? parseInt(m[0].replace(/,/g, ""), 10) : 0;
          };
          const imprM = (el.innerText || "").match(
            /(\d[\d,]*)\s+impressions?/i,
          );
          const timeM = (el.innerText || "").match(
            /\b\d+\s*(?:s|m|h|d|w|mo|y)\b/i,
          );
          posts.push({
            urn,
            text: (el.innerText || "").slice(0, 300),
            reactions: btnNum('button[aria-label*="Reaction button state"]'),
            comments: btnNum(
              'button[aria-label="Comment"], [aria-label="Comment"]',
            ),
            reposts: btnNum('button[aria-label="Repost"]'),
            impressions: imprM
              ? parseInt(imprM[1].replace(/,/g, ""), 10)
              : 0,
            posted: timeM ? timeM[0] : null,
          });
        });
      }
      const txt = document.body.innerText || "";
      // LinkedIn renders both "841 followers" and "Followers\n841".
      const fm =
        txt.match(/([\d,]+)\s*(followers|connections)/i) ||
        txt.match(/(followers|connections)\s*[\n:]+?\s*([\d,]+)/i);
      const fval = fm ? fm[1].match(/\d/) ? fm[1] : fm[2] : null;
      return {
        posts,
        followers: fval ? parseInt(fval.replace(/,/g, ""), 10) : null,
      };
    });

    let data = null;
    let lastErr = null;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        data = await extract();
        break;
      } catch (err) {
        lastErr = err;
        if (!String(err.message).includes("context was destroyed")) throw err;
        await page.waitForTimeout(2500);
      }
    }
    if (!data) throw lastErr;

    res.json({
      status: "ok",
      profile_url: profileUrl,
      followers: data.followers,
      posts: data.posts,
    });
  } catch (err) {
    const code = err.code === "RATE_LIMITED" ? 429 : 500;
    res.status(code).json({ error: err.message, code: err.code || "ERROR" });
  }
}

// ── API: Personal headline ─────────────────────────────────────────────────

async function handleUpdateHeadline(req, res) {
  const { headline } = req.body;
  if (!headline) return res.status(400).json({ error: "headline is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });

    // Navigate directly to the intro edit page (more reliable than clicking edit button)
    await navigate(`${_profileUrl.split("?")[0]}edit/intro`);
    await page.waitForTimeout(3000);

    // Find the headline contenteditable div (role=textbox)
    let editor = page.locator('div[role="textbox"]').first();
    if ((await editor.count()) === 0) {
      // Fallback: try textarea/input
      editor = page.locator("textarea:visible, input:visible").first();
    }

    if ((await editor.count()) === 0) {
      // Last resort: navigate to profile and try the old approach
      await navigateAndCheck(_profileUrl);
      await page.waitForTimeout(2000);
      const updatePrompt = page
        .getByText("Update headline", { exact: true })
        .first();
      const editPencil = page
        .locator(
          'button[aria-label*="Edit intro"], button[aria-label*="edit intro"]',
        )
        .first();
      if ((await updatePrompt.count()) > 0) {
        const handle = await updatePrompt.evaluateHandle(
          "el => el.closest('button, a, [role=\\'button\\']') || el.parentElement",
        );
        await page.evaluate("el => el.click()", handle);
      } else if ((await editPencil.count()) > 0) {
        await editPencil.click();
      } else {
        return res.status(404).json({
          error: "Could not locate the LinkedIn headline/intro editor",
        });
      }
      await page.waitForTimeout(4000);
      editor = page.locator('div[role="textbox"]').first();
      if ((await editor.count()) === 0) {
        editor = page
          .locator(
            "div[role='dialog'] textarea:visible, textarea:visible, [contenteditable='true']:visible",
          )
          .first();
      }
    }

    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the headline input field" });
    }

    await editor.click();
    await page.waitForTimeout(200);
    // Clear existing content
    await page.keyboard.press("Control+a");
    await page.keyboard.press("Delete");
    await page.waitForTimeout(200);
    await page.keyboard.type(headline);
    await page.waitForTimeout(500);

    await clickSave();
    res.json({ status: "ok", updated: ["headline"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal About ────────────────────────────────────────────────────

async function handleUpdateAbout(req, res) {
  const { about } = req.body;
  if (!about) return res.status(400).json({ error: "about is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });
    // Navigate directly to the profile page and wait for it to settle
    const cleanUrl = _profileUrl.split("?")[0];
    await navigate(cleanUrl);
    await page.waitForTimeout(5000);

    // Scroll down to trigger lazy-loaded About section
    for (let i = 0; i < 8; i++) {
      try {
        await page.evaluate(() => window.scrollBy(0, 800));
      } catch (_) {}
      await page.waitForTimeout(500);
    }
    await page.waitForTimeout(1000);

    // Try multiple strategies to find the About edit button
    let aboutBtn = page
      .locator('button[aria-label="Edit about"], a[aria-label="Edit about"]')
      .first();
    let found = false;
    if ((await aboutBtn.count()) > 0) {
      await aboutBtn.click();
      found = true;
    }
    if (!found) {
      // Try: pencil icon in the About section
      const aboutSection = page
        .locator("section:has(h2:has-text('About'))")
        .first();
      if ((await aboutSection.count()) > 0) {
        const pencil = aboutSection
          .locator('button[aria-label*="Edit"], button:has(svg[type="icon"])')
          .first();
        if ((await pencil.count()) > 0) {
          await pencil.click();
          found = true;
        }
      }
    }

    if (!found) {
      // Fallback: navigate to the edit details page directly
      await navigate(`${cleanUrl}edit/details/`);
      await page.waitForTimeout(5000);
      // Look for the About textarea in the edit details page
      const aboutTextarea = page.locator("textarea").first();
      if ((await aboutTextarea.count()) > 0) {
        await aboutTextarea.fill(about);
        await clickSave();
        return res.json({ status: "ok", updated: ["about"] });
      }
      // Try contenteditable
      const editor = page.locator('[contenteditable="true"]').first();
      if ((await editor.count()) > 0) {
        await editor.click();
        await page.keyboard.press("Control+a");
        await page.keyboard.press("Delete");
        await page.keyboard.type(about);
        await clickSave();
        return res.json({ status: "ok", updated: ["about"] });
      }
      return res
        .status(404)
        .json({ error: "Could not locate the About editor" });
    }

    await page.waitForTimeout(3000);

    const editor = page.locator('[contenteditable="true"]').first();
    if ((await editor.count()) === 0) {
      // Fallback: textarea
      const ta = page.locator("textarea:visible").first();
      if ((await ta.count()) === 0) {
        return res
          .status(404)
          .json({ error: "Could not locate the About editor" });
      }
      await ta.fill(about);
    } else {
      await editor.click();
      // Clear existing content
      await page.keyboard.press("Control+a");
      await page.keyboard.press("Delete");
      await page.keyboard.type(about);
    }

    await clickSave();
    res.json({ status: "ok", updated: ["about"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal cover photo ──────────────────────────────────────────────

async function handleUploadCover(req, res) {
  const { image_base64, filename } = req.body;
  if (!image_base64)
    return res.status(400).json({ error: "image_base64 is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });
    await navigateAndCheck(_profileUrl);

    // Click the "Edit cover photo" or camera icon on the cover area
    const coverEdit = page
      .locator(
        'button[aria-label*="cover"], button[aria-label*="Cover"], ' +
          'a[aria-label*="cover"], a[aria-label*="Cover"], ' +
          ".profile-background-editing-container button, " +
          'button:has-text("Add cover photo"), button:has-text("Edit cover photo")',
      )
      .first();

    if ((await coverEdit.count()) === 0) {
      // Hover over the cover area to reveal the edit button
      const coverArea = page
        .locator(
          '.profile-topcard-background-image, .pv-profile-background, [class*="cover"]',
        )
        .first();
      if ((await coverArea.count()) > 0) {
        await coverArea.hover();
        await page.waitForTimeout(1000);
      }
    }

    if ((await coverEdit.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the cover photo edit button" });
    }
    await coverEdit.click();
    await page.waitForTimeout(2000);

    // Upload the file
    const buffer = Buffer.from(image_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "cover.jpg");

    try {
      const fileInput = page
        .locator('input[type="file"][accept*="image"]')
        .first();
      await fileInput.setInputFiles(tmpPath);
      await page.waitForTimeout(3000);

      // Handle crop/adjust step — click "Apply" or "Save"
      for (const btnText of ["Apply", "Save", "Done", "Next"]) {
        const btn = page.locator(`button:has-text("${btnText}")`).first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
          break;
        }
      }

      // Final save
      await clickSave();
      res.json({ status: "ok", updated: ["cover"] });
    } finally {
      cleanupTempFile(tmpPath);
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal profile picture ──────────────────────────────────────────

async function handleUploadPicture(req, res) {
  const { image_base64, filename } = req.body;
  if (!image_base64)
    return res.status(400).json({ error: "image_base64 is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });
    await navigateAndCheck(_profileUrl);

    // Click the profile photo edit button (camera icon / "Edit photo")
    const picEdit = page
      .locator(
        'button[aria-label*="profile photo"], button[aria-label*="Edit photo"], ' +
          'button[aria-label*="Change photo"], a[aria-label*="profile photo"], ' +
          ".pv-top-card-profile-picture__edit-btn, " +
          'button:has-text("Add photo"), button:has-text("Edit photo"), button:has-text("Change photo")',
      )
      .first();

    if ((await picEdit.count()) === 0) {
      // Hover over the profile picture area
      const picArea = page
        .locator(
          '.pv-top-card-profile-picture, [class*="profile-photo"], .profile-photo-edit',
        )
        .first();
      if ((await picArea.count()) > 0) {
        await picArea.hover();
        await page.waitForTimeout(1000);
      }
    }

    if ((await picEdit.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the profile photo edit button" });
    }
    await picEdit.click();
    await page.waitForTimeout(2000);

    // Click "Upload" or "Frame" if a submenu appears
    const uploadOption = page
      .locator(
        'button:has-text("Upload"), button:has-text("Frame"), [data-control-name="upload_photo"]',
      )
      .first();
    if (await uploadOption.isVisible().catch(() => false)) {
      await uploadOption.click();
      await page.waitForTimeout(1000);
    }

    const buffer = Buffer.from(image_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "profile.jpg");

    try {
      const fileInput = page
        .locator('input[type="file"][accept*="image"]')
        .first();
      await fileInput.setInputFiles(tmpPath);
      await page.waitForTimeout(3000);

      // Handle crop step — LinkedIn shows a crop dialog with "Apply" then "Save"
      for (const btnText of ["Apply", "Save", "Done"]) {
        const btn = page
          .locator(
            `div[role="dialog"] button:has-text("${btnText}"), button:has-text("${btnText}")`,
          )
          .first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
        }
      }

      res.json({ status: "ok", updated: ["profile_picture"] });
    } finally {
      cleanupTempFile(tmpPath);
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal website (contact info) ───────────────────────────────────

async function handleUpdateWebsite(req, res) {
  const { website } = req.body;
  if (!website) return res.status(400).json({ error: "website is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });
    await navigateAndCheck(_profileUrl);

    // Open contact info dialog
    const contactBtn = page
      .locator('a:has-text("Contact info"), button:has-text("Contact info")')
      .first();
    if ((await contactBtn.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Contact info" button' });
    }
    await contactBtn.click();
    await page.waitForTimeout(2000);

    // Click "Edit" or "Add website" in the dialog
    const editBtn = page
      .locator(
        'div[role="dialog"] button:has-text("Edit"), div[role="dialog"] a:has-text("Edit")',
      )
      .first();
    if (await editBtn.isVisible().catch(() => false)) {
      await editBtn.click();
      await page.waitForTimeout(2000);
    }

    // Find the website input — it may be an input with a URL placeholder
    const websiteInput = page
      .locator(
        'div[role="dialog"] input[type="url"], div[role="dialog"] input[placeholder*="Website"], div[role="dialog"] input[placeholder*="website"], div[role="dialog"] input[placeholder*="http"]',
      )
      .first();
    if ((await websiteInput.count()) === 0) {
      // Fallback: look for any input in the dialog that's not the name
      const inputs = await page
        .locator('div[role="dialog"] input:visible')
        .all();
      for (const inp of inputs) {
        const ph = await inp.getAttribute("placeholder").catch(() => "");
        if (
          ph &&
          (ph.includes("http") ||
            ph.includes("url") ||
            ph.includes("Website") ||
            ph.includes("website"))
        ) {
          await inp.fill(website);
          await clickSave();
          res.json({ status: "ok", updated: ["website"] });
          return;
        }
      }
      return res
        .status(404)
        .json({ error: "Could not locate the website input in contact info" });
    }
    await websiteInput.fill(website);
    await clickSave();
    res.json({ status: "ok", updated: ["website"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal location ─────────────────────────────────────────────────

async function handleUpdateLocation(req, res) {
  const { location } = req.body;
  if (!location) return res.status(400).json({ error: "location is required" });
  try {
    await ensureBrowser();
    const _profileUrl = await resolveProfileUrl();
    if (!_profileUrl)
      return res.status(500).json({
        error: "Could not resolve LinkedIn profile URL (redirect loop)",
      });
    await navigateAndCheck(_profileUrl);

    // Open the intro editor (same as headline)
    const editPencil = page
      .locator(
        'button[aria-label*="Edit intro"], button[aria-label*="edit intro"]',
      )
      .first();
    const updatePrompt = page
      .getByText("Update headline", { exact: true })
      .first();

    if ((await editPencil.count()) > 0) {
      await editPencil.click();
    } else if ((await updatePrompt.count()) > 0) {
      const handle = await updatePrompt.evaluateHandle(
        "el => el.closest('button, a, [role=\\'button\\']') || el.parentElement",
      );
      await page.evaluate("el => el.click()", handle);
    } else {
      return res
        .status(404)
        .json({ error: "Could not locate the intro editor" });
    }
    await page.waitForTimeout(4000);

    // The location field is typically the last input in the intro dialog
    // It may have aria-label containing "location" or "Location"
    const allInputs = await page
      .locator(
        "div[role='dialog'] input:visible, div[role='dialog'] textarea:visible",
      )
      .all();
    let locationInput = null;
    for (const inp of allInputs) {
      const label = await inp.getAttribute("aria-label").catch(() => null);
      if (label && label.toLowerCase().includes("location")) {
        locationInput = inp;
        break;
      }
    }
    // Fallback: the last input in the dialog
    if (!locationInput && allInputs.length > 0) {
      locationInput = allInputs[allInputs.length - 1];
    }
    if (!locationInput) {
      return res
        .status(404)
        .json({ error: "Could not locate the location input" });
    }
    await locationInput.fill(location);
    await clickSave();
    res.json({ status: "ok", updated: ["location"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Add experience entry ──────────────────────────────────────────────

async function handleAddExperience(req, res) {
  const { title, company, start_date, end_date, description, current } =
    req.body;
  if (!title || !company) {
    return res.status(400).json({ error: "title and company are required" });
  }
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/in/me/edit/experience/");

    // Click "Add experience" button
    const addBtn = page
      .locator(
        'button:has-text("Add experience"), button[aria-label*="Add experience"]',
      )
      .first();
    if ((await addBtn.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Add experience" button' });
    }
    await addBtn.click();
    await page.waitForTimeout(2000);

    // Fill the form
    const titleInput = page
      .locator(
        'input[aria-label*="Title"], input[id*="title"], input[name*="title"]',
      )
      .first();
    if ((await titleInput.count()) > 0) {
      await titleInput.fill(title);
    }

    const companyInput = page
      .locator(
        'input[aria-label*="Company"], input[aria-label*="company"], input[id*="company"], input[name*="company"]',
      )
      .first();
    if ((await companyInput.count()) > 0) {
      await companyInput.fill(company);
      await page.waitForTimeout(1000);
      // Click the first dropdown suggestion if available
      const suggestion = page
        .locator(
          '[role="option"], [role="listbox"] div, .basic-typeahead__triggered-content div',
        )
        .first();
      if (await suggestion.isVisible().catch(() => false)) {
        await suggestion.click();
        await page.waitForTimeout(500);
      }
    }

    if (current) {
      const currentCheckbox = page
        .locator(
          'input[type="checkbox"][id*="current"], input[type="checkbox"][aria-label*="current"], input[type="checkbox"][aria-label*="Current"]',
        )
        .first();
      if ((await currentCheckbox.count()) > 0) {
        const isChecked = await currentCheckbox.isChecked();
        if (!isChecked) await currentCheckbox.click();
      }
    }

    if (start_date) {
      const startInput = page
        .locator(
          'input[aria-label*="Start"], input[id*="start"], input[name*="start"]',
        )
        .first();
      if ((await startInput.count()) > 0) {
        await startInput.fill(start_date);
      }
    }

    if (end_date && !current) {
      const endInput = page
        .locator(
          'input[aria-label*="End"], input[id*="end"], input[name*="end"]',
        )
        .first();
      if ((await endInput.count()) > 0) {
        await endInput.fill(end_date);
      }
    }

    if (description) {
      const descInput = page
        .locator(
          'textarea[aria-label*="Description"], textarea[id*="description"], textarea[name*="description"]',
        )
        .first();
      if ((await descInput.count()) > 0) {
        await descInput.fill(description);
      }
    }

    await clickSave();
    res.json({
      status: "ok",
      updated: ["experience"],
      entry: { title, company, start_date, end_date, current },
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Add education entry ───────────────────────────────────────────────

async function handleAddEducation(req, res) {
  const { school, degree, field_of_study, start_date, end_date, description } =
    req.body;
  if (!school) {
    return res.status(400).json({ error: "school is required" });
  }
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/in/me/edit/education/");

    const addBtn = page
      .locator(
        'button:has-text("Add education"), button[aria-label*="Add education"]',
      )
      .first();
    if ((await addBtn.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Add education" button' });
    }
    await addBtn.click();
    await page.waitForTimeout(2000);

    const schoolInput = page
      .locator(
        'input[aria-label*="School"], input[aria-label*="school"], input[id*="school"], input[name*="school"]',
      )
      .first();
    if ((await schoolInput.count()) > 0) {
      await schoolInput.fill(school);
      await page.waitForTimeout(1000);
      const suggestion = page
        .locator('[role="option"], .basic-typeahead__triggered-content div')
        .first();
      if (await suggestion.isVisible().catch(() => false)) {
        await suggestion.click();
        await page.waitForTimeout(500);
      }
    }

    if (degree) {
      const degreeInput = page
        .locator('input[aria-label*="Degree"], input[id*="degree"]')
        .first();
      if ((await degreeInput.count()) > 0) await degreeInput.fill(degree);
    }

    if (field_of_study) {
      const fosInput = page
        .locator(
          'input[aria-label*="field"], input[aria-label*="Field"], input[id*="field"]',
        )
        .first();
      if ((await fosInput.count()) > 0) await fosInput.fill(field_of_study);
    }

    if (start_date) {
      const startInput = page
        .locator('select[aria-label*="Start"], select[id*="start"]')
        .first();
      if ((await startInput.count()) > 0)
        await startInput.selectOption(start_date);
    }

    if (end_date) {
      const endInput = page
        .locator('select[aria-label*="End"], select[id*="end"]')
        .first();
      if ((await endInput.count()) > 0) await endInput.selectOption(end_date);
    }

    if (description) {
      const descInput = page
        .locator(
          'textarea[aria-label*="Description"], textarea[id*="description"]',
        )
        .first();
      if ((await descInput.count()) > 0) await descInput.fill(description);
    }

    await clickSave();
    res.json({
      status: "ok",
      updated: ["education"],
      entry: { school, degree, field_of_study },
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Add skill ─────────────────────────────────────────────────────────

async function handleAddSkill(req, res) {
  const { skill } = req.body;
  if (!skill) return res.status(400).json({ error: "skill is required" });
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/in/me/edit/skills/");

    // Click "Add a new skill" button
    const addBtn = page
      .locator(
        'button:has-text("Add a new skill"), button[aria-label*="Add skill"], button:has-text("Add skill")',
      )
      .first();
    if ((await addBtn.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Add skill" button' });
    }
    await addBtn.click();
    await page.waitForTimeout(2000);

    const skillInput = page
      .locator(
        'input[aria-label*="skill"], input[aria-label*="Skill"], input[placeholder*="skill"], input[placeholder*="Skill"]',
      )
      .first();
    if ((await skillInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the skill input" });
    }
    await skillInput.fill(skill);
    await page.waitForTimeout(1000);

    // Click the first suggestion if available
    const suggestion = page
      .locator(
        '[role="option"], .basic-typeahead__triggered-content div, [data-test-skill-option]',
      )
      .first();
    if (await suggestion.isVisible().catch(() => false)) {
      await suggestion.click();
      await page.waitForTimeout(500);
    }

    await clickSave();
    res.json({ status: "ok", updated: ["skills"], skill });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company page read ─────────────────────────────────────────────────

async function handleReadCompany(req, res) {
  const { vanity } = req.params;
  try {
    await ensureBrowser();
    // Navigate to the public about page. If redirected to admin dashboard,
    // try the edit page to read tagline/description instead.
    await navigate(`https://www.linkedin.com/company/${vanity}/about/`);
    await page.waitForTimeout(2000);
    await settle();

    const currentUrl = page.url();
    const isAdminRedirect = currentUrl.includes("/admin/");

    const result = {
      vanity,
      url: currentUrl,
      name: null,
      about: null,
      website: null,
      industry: null,
      specialties: null,
      logo_url: null,
      cover_url: null,
    };

    if (isAdminRedirect) {
      // Extract company numeric ID from the redirect URL
      const companyIdMatch = currentUrl.match(/\/company\/(\d+)\//);
      const companyId = companyIdMatch ? companyIdMatch[1] : null;
      const editUrl = companyId
        ? `https://www.linkedin.com/company/${companyId}/admin/edit/?editPageActiveTab=info`
        : `https://www.linkedin.com/company/${vanity}/admin/edit/?editPageActiveTab=info`;
      await navigate(editUrl);
      await page.waitForTimeout(3000);
      await settle();

      // Name
      const nameInput = page.locator("#organization-name-field");
      if ((await nameInput.count()) > 0) {
        result.name = (await nameInput.inputValue()).trim();
      }

      // Tagline as headline
      const taglineInput = page.locator("#organization-tagline-field");
      if ((await taglineInput.count()) > 0) {
        result.tagline = (await taglineInput.inputValue()).trim();
      }

      // About / description
      const descInput = page.locator("#organization-description-field");
      if ((await descInput.count()) > 0) {
        result.about = (await descInput.inputValue()).trim();
      }

      // Website
      const websiteInput = page.locator("#organization-website-field");
      if ((await websiteInput.count()) > 0) {
        result.website = (await websiteInput.inputValue()).trim();
      }

      // Industry
      const industryInput = page.locator("#organization-industry-typeahead");
      if ((await industryInput.count()) > 0) {
        result.industry = (await industryInput.inputValue()).trim();
      }
    } else {
      // Public page parsing
      // Name
      const nameEl = page.locator("h1, h2.org-top-card-summary__title").first();
      if ((await nameEl.count()) > 0) {
        result.name = (await nameEl.innerText()).trim();
      }

      // About / description
      const aboutEl = page
        .locator(
          'p.org-about-us-organization-description__text, section:has(h2:has-text("About")) p, div[class*="organization-description"]',
        )
        .first();
      if ((await aboutEl.count()) > 0) {
        result.about = (await aboutEl.innerText()).trim();
      }

      // Website, industry, specialties from the details section
      const detailsDl = page
        .locator("dl.org-page-details__definition-list")
        .first();
      if ((await detailsDl.count()) > 0) {
        const dtElements = await detailsDl.locator("dt").all();
        const ddElements = await detailsDl.locator("dd").all();
        for (
          let i = 0;
          i < Math.min(dtElements.length, ddElements.length);
          i++
        ) {
          const label = (await dtElements[i].innerText()).trim().toLowerCase();
          const value = (await ddElements[i].innerText()).trim();
          if (label.includes("website")) result.website = value;
          if (label.includes("industry")) result.industry = value;
          if (label.includes("specialties"))
            result.specialties = value.split(",").map((s) => s.trim());
        }
      }

      // Logo
      const logoImg = page
        .locator(
          'img.org-top-card-primary-content__logo, img[class*="company-logo"]',
        )
        .first();
      if ((await logoImg.count()) > 0) {
        result.logo_url = await logoImg.getAttribute("src");
      }

      // Cover
      const coverImg = page
        .locator('img.org-top-card-background-image, img[class*="cover"]')
        .first();
      if ((await coverImg.count()) > 0) {
        result.cover_url = await coverImg.getAttribute("src");
      }
    }

    res.json({ status: "ok", company: result });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company About ─────────────────────────────────────────────────────

async function handleUpdateCompanyAbout(req, res) {
  const { vanity } = req.params;
  const { about } = req.body;
  if (!about) return res.status(400).json({ error: "about is required" });
  try {
    await ensureBrowser();
    // Navigate to the public about page first
    await navigate(`https://www.linkedin.com/company/${vanity}/about/`);
    await page.waitForTimeout(2000);

    // Check if we got redirected to admin dashboard (happens for page admins)
    const currentUrl = page.url();
    if (currentUrl.includes("/admin/")) {
      // Navigate to the admin "Edit Page" overview section
      await navigate(
        `https://www.linkedin.com/company/${vanity}/admin/overview/`,
      );
      await page.waitForTimeout(3000);
    }

    // Try multiple edit button selectors for different LinkedIn layouts
    const editSelectors = [
      'button[aria-label*="Edit about"]',
      'button[aria-label*="edit about"]',
      'button:has-text("Edit overview")',
      'a:has-text("Edit overview")',
      'button:has-text("Edit about")',
      'button[aria-label*="Edit intro"]',
      'button[aria-label*="Edit description"]',
      'a:has-text("Edit details")',
      'button:has-text("Edit details")',
      // Admin layout: "Edit Page" → overview edit
      'button:has-text("Edit Page")',
      'a:has-text("Edit Page")',
    ];

    let editBtn = null;
    for (const sel of editSelectors) {
      const loc = page.locator(sel).first();
      if (
        (await loc.count()) > 0 &&
        (await loc.isVisible().catch(() => false))
      ) {
        editBtn = loc;
        break;
      }
    }

    // If no edit button found, try clicking "Edit Page" in the admin nav first
    if (!editBtn) {
      const editPageLink = page
        .locator('a:has-text("Edit Page"), button:has-text("Edit Page")')
        .first();
      if ((await editPageLink.count()) > 0) {
        await editPageLink.click();
        await page.waitForTimeout(3000);
        // Now look for the about/description edit button
        for (const sel of editSelectors.slice(0, 6)) {
          const loc = page.locator(sel).first();
          if (
            (await loc.count()) > 0 &&
            (await loc.isVisible().catch(() => false))
          ) {
            editBtn = loc;
            break;
          }
        }
      }
    }

    if (!editBtn) {
      // Take a screenshot for debugging
      const dbgShot = await page
        .screenshot({ type: "png" })
        .then((s) => saveDebugScreenshot(s, "li-edit-debug"))
        .catch(() => null);
      return res.status(404).json({
        error: 'Could not locate the company "Edit about" button',
        url: page.url(),
      });
    }
    await editBtn.click();
    await page.waitForTimeout(3000);

    // Find the contenteditable or textarea editor
    const editor = page
      .locator('[contenteditable="true"], textarea:visible')
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the company About editor" });
    }

    const isContentEditable = await editor
      .getAttribute("contenteditable")
      .catch(() => null);
    if (isContentEditable === "true") {
      await editor.click();
      await page.keyboard.press("Control+a");
      await page.keyboard.press("Delete");
      await page.keyboard.type(about);
    } else {
      await editor.fill(about);
    }

    await clickSave();
    res.json({ status: "ok", updated: ["about"], vanity });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company website ───────────────────────────────────────────────────

async function handleUpdateCompanyWebsite(req, res) {
  const { vanity } = req.params;
  const { website } = req.body;
  if (!website) return res.status(400).json({ error: "website is required" });
  try {
    await ensureBrowser();
    await navigate(`https://www.linkedin.com/company/${vanity}/about/`);

    // Click "Edit" in the details section
    const editBtn = page
      .locator(
        'button[aria-label*="Edit details"], button:has-text("Edit details"), button[aria-label*="Edit info"]',
      )
      .first();
    if ((await editBtn.count()) === 0) {
      // Try the overview edit
      const overviewEdit = page
        .locator(
          'button:has-text("Edit overview"), a:has-text("Edit overview")',
        )
        .first();
      if ((await overviewEdit.count()) > 0) {
        await overviewEdit.click();
        await page.waitForTimeout(3000);
      } else {
        return res
          .status(404)
          .json({ error: "Could not locate the company edit button" });
      }
    } else {
      await editBtn.click();
      await page.waitForTimeout(3000);
    }

    // Find the website input
    const websiteInput = page
      .locator(
        'input[aria-label*="Website"], input[aria-label*="website"], input[placeholder*="Website"], input[placeholder*="website"], input[type="url"]',
      )
      .first();
    if ((await websiteInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the website input" });
    }
    await websiteInput.fill(website);
    await clickSave();
    res.json({ status: "ok", updated: ["website"], vanity });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company specialties ───────────────────────────────────────────────

async function handleUpdateCompanySpecialties(req, res) {
  const { vanity } = req.params;
  const { specialties } = req.body;
  if (!specialties || !Array.isArray(specialties)) {
    return res
      .status(400)
      .json({ error: "specialties must be an array of strings" });
  }
  try {
    await ensureBrowser();
    // LinkedIn rejects /company/<vanity>/admin/edit/ (redirects to
    // /company/unavailable/). Resolve the vanity first — /company/<vanity>/
    // lands on /company/<numericId>/admin/dashboard/ — then build the edit
    // URL from the numeric id LinkedIn itself gives us.
    await navigate(`https://www.linkedin.com/company/${vanity}/`);
    await page.waitForTimeout(2500);
    const orgMatch = page.url().match(/\/company\/(\d+)/);
    const orgId = orgMatch ? orgMatch[1] : vanity;
    await navigate(`https://www.linkedin.com/company/${orgId}/admin/edit/`);
    await page.waitForTimeout(3000);

    // Specialties live in the "Details" tab panel — hidden until activated.
    const detailsTab = page
      .locator('button.org-page-edit__tab:has-text("Details")')
      .first();
    if ((await detailsTab.count()) > 0) {
      await detailsTab.click();
      await page.waitForTimeout(1500);
    }

    // Find the specialties section by looking for the h4 heading
    const specHeading = page.locator('h4:has-text("Specialties")').first();
    if ((await specHeading.count()) === 0) {
      return res.status(404).json({
        error: "Could not locate the Specialties section on the edit page",
      });
    }

    // Scroll to the specialties section
    await specHeading.scrollIntoViewIfNeeded();
    await page.waitForTimeout(1000);

    // Find the pill input within the specialties section
    const specInput = page.locator("input.artdeco-pill__input").first();
    if ((await specInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the specialties input" });
    }

    // The "Add a specialty" ghost div is aria-hidden decoration — the real
    // text input sits on top and intercepts pointer events. Focus it
    // directly and type real keystrokes (Ember ignores fill()-injected
    // values; LinkedIn commits a pill on Enter).
    for (const s of specialties) {
      await specInput.click();
      await specInput.pressSequentially(s, { delay: 40 });
      await page.waitForTimeout(400);
      await page.keyboard.press("Enter");
      await page.waitForTimeout(800);
    }

    await clickSave();
    res.json({ status: "ok", updated: ["specialties"], vanity, specialties });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company logo ──────────────────────────────────────────────────────

async function handleUploadCompanyLogo(req, res) {
  const { vanity } = req.params;
  const { image_base64, filename } = req.body;
  if (!image_base64)
    return res.status(400).json({ error: "image_base64 is required" });
  try {
    await ensureBrowser();
    await navigate(`https://www.linkedin.com/company/${vanity}/about/`);

    // Click the logo edit button
    const logoEdit = page
      .locator(
        'button[aria-label*="logo"], button[aria-label*="Logo"], button[aria-label*="Edit logo"], .org-top-card-primary-content__logo button, button:has-text("Edit logo")',
      )
      .first();
    if ((await logoEdit.count()) === 0) {
      // Hover over the logo area
      const logoArea = page
        .locator(
          '.org-top-card-primary-content__logo, img[class*="company-logo"]',
        )
        .first();
      if ((await logoArea.count()) > 0) {
        await logoArea.hover();
        await page.waitForTimeout(1000);
      }
    }
    if ((await logoEdit.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the logo edit button" });
    }
    await logoEdit.click();
    await page.waitForTimeout(2000);

    const buffer = Buffer.from(image_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "logo.jpg");
    try {
      const fileInput = page
        .locator('input[type="file"][accept*="image"]')
        .first();
      await fileInput.setInputFiles(tmpPath);
      await page.waitForTimeout(3000);

      // Handle crop
      for (const btnText of ["Apply", "Save", "Done"]) {
        const btn = page.locator(`button:has-text("${btnText}")`).first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
        }
      }
      res.json({ status: "ok", updated: ["logo"], vanity });
    } finally {
      cleanupTempFile(tmpPath);
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Company cover ─────────────────────────────────────────────────────

async function handleUploadCompanyCover(req, res) {
  const { vanity } = req.params;
  const { image_base64, filename } = req.body;
  if (!image_base64)
    return res.status(400).json({ error: "image_base64 is required" });
  try {
    await ensureBrowser();
    await navigate(`https://www.linkedin.com/company/${vanity}/about/`);

    const coverEdit = page
      .locator(
        'button[aria-label*="cover"], button[aria-label*="Cover"], button[aria-label*="background"], button:has-text("Edit cover")',
      )
      .first();
    if ((await coverEdit.count()) === 0) {
      const coverArea = page
        .locator('.org-top-card-background, [class*="cover"]')
        .first();
      if ((await coverArea.count()) > 0) {
        await coverArea.hover();
        await page.waitForTimeout(1000);
      }
    }
    if ((await coverEdit.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the cover edit button" });
    }
    await coverEdit.click();
    await page.waitForTimeout(2000);

    const buffer = Buffer.from(image_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "cover.jpg");
    try {
      const fileInput = page
        .locator('input[type="file"][accept*="image"]')
        .first();
      await fileInput.setInputFiles(tmpPath);
      await page.waitForTimeout(3000);

      for (const btnText of ["Apply", "Save", "Done", "Next"]) {
        const btn = page.locator(`button:has-text("${btnText}")`).first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
          break;
        }
      }
      await clickSave();
      res.json({ status: "ok", updated: ["cover"], vanity });
    } finally {
      cleanupTempFile(tmpPath);
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Post text to personal feed ────────────────────────────────────────

async function handlePostText(req, res) {
  const { message, visibility } = req.body;
  if (!message) return res.status(400).json({ error: "message is required" });
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/feed/");

    // Click the "Start a post" button
    const startPost = page
      .locator(
        'button:has-text("Start a post"), button[aria-label*="Start a post"], [data-control-name="start_post"]',
      )
      .first();
    if ((await startPost.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Start a post" button' });
    }
    await startPost.click();
    await page.waitForTimeout(3000);

    // Find the contenteditable editor in the dialog
    const editor = page
      .locator('div[role="dialog"] [contenteditable="true"]')
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post editor" });
    }
    await editor.click();
    await page.keyboard.type(message);
    await page.waitForTimeout(1000);

    // Set visibility if specified (public/connections)
    if (visibility) {
      const visBtn = page
        .locator(
          'div[role="dialog"] button[aria-label*="Share with"], div[role="dialog"] button:has-text("Anyone"), div[role="dialog"] button:has-text("Connections only")',
        )
        .first();
      if (await visBtn.isVisible().catch(() => false)) {
        await visBtn.click();
        await page.waitForTimeout(1000);
        const option = page
          .locator(
            `div[role="menu"] div:has-text("${visibility === "public" ? "Anyone" : "Connections only"}")`,
          )
          .first();
        if (await option.isVisible().catch(() => false)) {
          await option.click();
          await page.waitForTimeout(500);
        }
      }
    }

    // Click Post button
    const postBtn = page
      .locator('div[role="dialog"] button:has-text("Post")')
      .first();
    if ((await postBtn.count()) === 0) {
      return res.status(404).json({ error: "Could not find the Post button" });
    }
    await postBtn.click();
    await settle();

    // Try to extract the post URL from the feed
    let postUrl = null;
    try {
      await page.waitForTimeout(3000);
      const postLink = page.locator('a[href*="/feed/update/"]').first();
      if ((await postLink.count()) > 0) {
        postUrl = await postLink.getAttribute("href");
        if (postUrl && !postUrl.startsWith("http")) {
          postUrl = "https://www.linkedin.com" + postUrl;
        }
      }
    } catch (_) {}

    res.json({ status: "ok", posted: true, url: postUrl });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Post image(s) to personal feed ────────────────────────────────────

async function handlePostImage(req, res) {
  const { message, images, visibility } = req.body;
  if (!images || !Array.isArray(images) || images.length === 0) {
    return res.status(400).json({ error: "images must be a non-empty array" });
  }
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/feed/");

    const startPost = page
      .locator(
        'button:has-text("Start a post"), button[aria-label*="Start a post"], [data-control-name="start_post"]',
      )
      .first();
    if ((await startPost.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Start a post" button' });
    }
    await startPost.click();
    await page.waitForTimeout(3000);

    // Upload images via file input
    const tmpPaths = [];
    for (const img of images) {
      const buffer = Buffer.from(img.image_base64, "base64");
      const tmp = bufferToTempFile(buffer, img.filename || "image.jpg");
      tmpPaths.push(tmp);
    }

    try {
      const fileInput = page
        .locator('div[role="dialog"] input[type="file"]')
        .first();
      if ((await fileInput.count()) === 0) {
        // Try the media icon button
        const mediaBtn = page
          .locator(
            'div[role="dialog"] button[aria-label*="Add a photo"], div[role="dialog"] button[aria-label*="media"], div[role="dialog"] button[aria-label*="Image"]',
          )
          .first();
        if ((await mediaBtn.count()) > 0) {
          await mediaBtn.click();
          await page.waitForTimeout(1000);
        }
      }
      await fileInput.setInputFiles(tmpPaths);
      await page.waitForTimeout(5000);

      // Add caption
      if (message) {
        const editor = page
          .locator('div[role="dialog"] [contenteditable="true"]')
          .first();
        if ((await editor.count()) > 0) {
          await editor.click();
          await page.keyboard.type(message);
          await page.waitForTimeout(1000);
        }
      }

      // Click Post
      const postBtn = page
        .locator('div[role="dialog"] button:has-text("Post")')
        .first();
      if ((await postBtn.count()) === 0) {
        return res
          .status(404)
          .json({ error: "Could not find the Post button" });
      }
      await postBtn.click();
      await settle();

      let postUrl = null;
      try {
        await page.waitForTimeout(3000);
        const postLink = page.locator('a[href*="/feed/update/"]').first();
        if ((await postLink.count()) > 0) {
          postUrl = await postLink.getAttribute("href");
          if (postUrl && !postUrl.startsWith("http")) {
            postUrl = "https://www.linkedin.com" + postUrl;
          }
        }
      } catch (_) {}

      res.json({ status: "ok", posted: true, url: postUrl });
    } finally {
      for (const p of tmpPaths) {
        cleanupTempFile(p);
      }
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Post link/article to personal feed ────────────────────────────────

async function handlePostLink(req, res) {
  const { url, message, visibility } = req.body;
  if (!url) return res.status(400).json({ error: "url is required" });
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/feed/");

    const startPost = page
      .locator(
        'button:has-text("Start a post"), button[aria-label*="Start a post"], [data-control-name="start_post"]',
      )
      .first();
    if ((await startPost.count()) === 0) {
      return res
        .status(404)
        .json({ error: 'Could not find "Start a post" button' });
    }
    await startPost.click();
    await page.waitForTimeout(3000);

    const editor = page
      .locator('div[role="dialog"] [contenteditable="true"]')
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post editor" });
    }
    await editor.click();

    if (message) {
      await page.keyboard.type(message + "\n");
    }
    await page.keyboard.type(url);
    await page.waitForTimeout(3000);

    // Wait for link preview to generate
    await page.waitForTimeout(3000);

    const postBtn = page
      .locator('div[role="dialog"] button:has-text("Post")')
      .first();
    if ((await postBtn.count()) === 0) {
      return res.status(404).json({ error: "Could not find the Post button" });
    }
    await postBtn.click();
    await settle();

    let postUrl = null;
    try {
      await page.waitForTimeout(3000);
      const postLink = page.locator('a[href*="/feed/update/"]').first();
      if ((await postLink.count()) > 0) {
        postUrl = await postLink.getAttribute("href");
        if (postUrl && !postUrl.startsWith("http")) {
          postUrl = "https://www.linkedin.com" + postUrl;
        }
      }
    } catch (_) {}

    res.json({ status: "ok", posted: true, url: postUrl });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Post to Company page ──────────────────────────────────────────────

async function handleCompanyPostText(req, res) {
  const { vanity } = req.params;
  const { message } = req.body;
  if (!message) return res.status(400).json({ error: "message is required" });
  try {
    await ensureBrowser();
    await navigate(`https://www.linkedin.com/company/${vanity}/feed/`);

    const startPost = page
      .locator(
        'button:has-text("Start a post"), button[aria-label*="Start a post"]',
      )
      .first();
    if ((await startPost.count()) === 0) {
      return res.status(404).json({
        error: 'Could not find "Start a post" button on company page',
      });
    }
    await startPost.click();
    await page.waitForTimeout(3000);

    const editor = page
      .locator('div[role="dialog"] [contenteditable="true"]')
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post editor" });
    }
    await editor.click();
    await page.keyboard.type(message);
    await page.waitForTimeout(1000);

    const postBtn = page
      .locator('div[role="dialog"] button:has-text("Post")')
      .first();
    if ((await postBtn.count()) === 0) {
      return res.status(404).json({ error: "Could not find the Post button" });
    }
    await postBtn.click();
    await settle();

    let postUrl = null;
    try {
      await page.waitForTimeout(3000);
      const postLink = page.locator('a[href*="/feed/update/"]').first();
      if ((await postLink.count()) > 0) {
        postUrl = await postLink.getAttribute("href");
        if (postUrl && !postUrl.startsWith("http")) {
          postUrl = "https://www.linkedin.com" + postUrl;
        }
      }
    } catch (_) {}

    res.json({ status: "ok", posted: true, vanity, url: postUrl });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handleCompanyPostImage(req, res) {
  const { vanity } = req.params;
  const { message, images } = req.body;
  if (!images || !Array.isArray(images) || images.length === 0) {
    return res.status(400).json({ error: "images must be a non-empty array" });
  }
  try {
    await ensureBrowser();
    await navigate(`https://www.linkedin.com/company/${vanity}/feed/`);

    const startPost = page
      .locator(
        'button:has-text("Start a post"), button[aria-label*="Start a post"]',
      )
      .first();
    if ((await startPost.count()) === 0) {
      return res.status(404).json({
        error: 'Could not find "Start a post" button on company page',
      });
    }
    await startPost.click();
    await page.waitForTimeout(3000);

    const tmpPaths = [];
    for (const img of images) {
      const buffer = Buffer.from(img.image_base64, "base64");
      const tmp = bufferToTempFile(buffer, img.filename || "image.jpg");
      tmpPaths.push(tmp);
    }

    try {
      const fileInput = page
        .locator('div[role="dialog"] input[type="file"]')
        .first();
      if ((await fileInput.count()) === 0) {
        const mediaBtn = page
          .locator(
            'div[role="dialog"] button[aria-label*="Add a photo"], div[role="dialog"] button[aria-label*="media"], div[role="dialog"] button[aria-label*="Image"]',
          )
          .first();
        if ((await mediaBtn.count()) > 0) {
          await mediaBtn.click();
          await page.waitForTimeout(1000);
        }
      }
      await fileInput.setInputFiles(tmpPaths);
      await page.waitForTimeout(5000);

      if (message) {
        const editor = page
          .locator('div[role="dialog"] [contenteditable="true"]')
          .first();
        if ((await editor.count()) > 0) {
          await editor.click();
          await page.keyboard.type(message);
          await page.waitForTimeout(1000);
        }
      }

      const postBtn = page
        .locator('div[role="dialog"] button:has-text("Post")')
        .first();
      if ((await postBtn.count()) === 0) {
        return res
          .status(404)
          .json({ error: "Could not find the Post button" });
      }
      await postBtn.click();
      await settle();

      let postUrl = null;
      try {
        await page.waitForTimeout(3000);
        const postLink = page.locator('a[href*="/feed/update/"]').first();
        if ((await postLink.count()) > 0) {
          postUrl = await postLink.getAttribute("href");
          if (postUrl && !postUrl.startsWith("http")) {
            postUrl = "https://www.linkedin.com" + postUrl;
          }
        }
      } catch (_) {}

      res.json({ status: "ok", posted: true, vanity, url: postUrl });
    } finally {
      for (const p of tmpPaths) {
        cleanupTempFile(p);
      }
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── Server setup ───────────────────────────────────────────────────────────

const app = express();
app.use(express.json({ limit: "50mb" }));

const apiLimiter = rateLimit({
  windowMs: 60_000,
  max: 60,
  standardHeaders: true,
  legacyHeaders: false,
  skip: (req) => req.path === "/health",
});
const authLimiter = rateLimit({
  windowMs: 15 * 60_000,
  max: 10,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many requests" },
});
app.use(apiLimiter);

// Flow mutex: while a long page-driving flow owns the shared tab
// (newsletter publish, post, DM send — see withFlow), every other
// endpoint that could navigate or mutate the page gets a 409. Only
// read-only probes stay live. This is the systemic fix for the
// warm_linkedin_prospects / session-check hijacks that kept killing
// in-flight publishes (2026-12-10).
const FLOW_ALLOW_RE =
  /^\/(health|session|screenshot|debug\/(eval|frame-eval|page-text|buttons|all-cookies|wait|form-html|screenshot))\/?$/;
app.use((req, res, next) => {
  if (!flowInFlight) return next();
  // POST /session navigates too — only the GET probe is safe mid-flow.
  if (req.path === "/session" && req.method !== "GET") {
    return res.status(409).json({
      error: "browser flow in flight — endpoint refused",
      busy: true,
      url: page ? page.url() : null,
    });
  }
  if (FLOW_ALLOW_RE.test(req.path)) return next();
  res.status(409).json({
    error: "browser flow in flight — endpoint refused",
    busy: true,
    url: page ? page.url() : null,
  });
});

// Health check
app.get("/health", (req, res) => {
  const rl = readRateLimitState();
  const cooling = !!(rl && rl.until && Date.now() < rl.until);
  res.json({
    status: "ok",
    service: "linkedin-browser-sidecar",
    has_session: !!storageState || fs.existsSync(SESSION_FILE),
    rate_limited: cooling,
    rate_limit_until: cooling ? rl.until : null,
    rate_limit_reason: cooling ? rl.reason || null : null,
    cooldown_ended_at: (() => {
      try {
        return JSON.parse(fs.readFileSync(RATE_LIMIT_HISTORY_FILE, "utf-8")).endedAt || null;
      } catch (_) {
        return null;
      }
    })(),
    proxy: !!(process.env.LINKEDIN_PROXY || process.env.PROXY_URL),
    browser_connected: !!(browser && browser.isConnected()),
    page_ok: !pageNeedsRecovery(page, crashTracker),
  });
});

app.post("/session/clear-rate-limit", (req, res) => {
  clearRateLimit();
  res.json({ status: "ok", cleared: true });
});

// Session
app.post("/session", authLimiter, handleSetSession);
app.get("/session", handleCheckSession);
app.post("/login", authLimiter, handleLogin);
app.post("/login/start", authLimiter, handleLoginStart);
app.post("/login/verify", authLimiter, handleLoginVerify);
app.post("/login/cancel", authLimiter, handleLoginCancel);

// Personal profile
app.get("/profile", handleReadProfile);
app.get("/profile/activity", handleProfileActivity);
app.post("/profile/headline", handleUpdateHeadline);
app.post("/profile/about", handleUpdateAbout);
app.post("/profile/cover", handleUploadCover);
app.post("/profile/picture", handleUploadPicture);
app.post("/profile/website", handleUpdateWebsite);
app.post("/profile/location", handleUpdateLocation);
app.post("/profile/experience", handleAddExperience);
app.post("/profile/education", handleAddEducation);
app.post("/profile/skills", handleAddSkill);

// Debug: evaluate JS in the live page (internal only, unauthenticated bridge).
// Accepts both calling conventions used across the stack:
//   {expr}   — statement body wrapped as `(async () => { <expr> })()`
//              (li_portal_sidecar, engagement ingest, member_dp_probe, …)
//   {script} — a raw expression/string passed straight to page.evaluate
//              (linkedin_ads_control, linkedin_ads_report, sync script, …)
// Responds with BOTH `value` and `result` keys carrying the same payload
// so either caller shape keeps working.
app.post("/debug/eval", async (req, res) => {
  const { expr, script } = req.body || {};
  if (expr === undefined && script === undefined) {
    return res.status(400).json({ error: "expr or script is required" });
  }
  try {
    await ensureBrowser();
    const value = expr !== undefined
      ? await page.evaluate(`(async () => { ${expr} })()`)
      : await page.evaluate(script);
    res.json({ status: "ok", url: page.url(), value, result: value });
  } catch (err) {
    res.status(500).json({ error: err.message, url: page ? page.url() : null });
  }
});

// Debug: real keystroke typing into a selector (trusted key events).
app.post("/debug/type", async (req, res) => {
  const { selector, text, delay, force } = req.body || {};
  if (!text) return res.status(400).json({ error: "text required" });
  try {
    await ensureBrowser();
    if (selector) {
      if (force) {
        await page.locator(selector).first().click({ force: true, timeout: 5000 }).catch(() => {});
      } else {
        await page.waitForSelector(selector, { timeout: 8000 });
        await page.click(selector);
      }
    }
    await page.keyboard.type(text, { delay: delay || 60 });
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: click a selector (trusted click).
app.post("/debug/click", async (req, res) => {
  const { selector } = req.body || {};
  if (!selector) return res.status(400).json({ error: "selector required" });
  try {
    await ensureBrowser();
    await page.click(selector, { timeout: 8000 });
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: set files on an input[type=file] via base64 payload (trusted
// file-chooser path — needed for LinkedIn dev-app creation logo upload).
app.post("/debug/upload", async (req, res) => {
  const { selector, base64, filename } = req.body || {};
  if (!selector || !base64) {
    return res.status(400).json({ error: "selector and base64 required" });
  }
  try {
    await ensureBrowser();
    const buffer = Buffer.from(base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "upload.png");
    await page.locator(selector).first().setInputFiles(tmpPath, { timeout: 8000 });
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: evaluate JS inside a child frame (iframe) matched by URL substring.
// Needed for LinkedIn OAuth consent screens rendered inside iframes.
app.post("/debug/frame-eval", async (req, res) => {
  const { urlMatch, expr } = req.body || {};
  if (!expr) return res.status(400).json({ error: "expr required" });
  try {
    await ensureBrowser();
    const frame = page.frames().find(
      (f) => f !== page.mainFrame() && (!urlMatch || f.url().includes(urlMatch))
    );
    if (!frame) {
      return res.status(404).json({
        error: "no matching frame",
        frames: page.frames().map((f) => f.url()).slice(0, 20),
      });
    }
    const value = await frame.evaluate(`(async () => { ${expr} })()`);
    res.json({ status: "ok", frameUrl: frame.url(), value });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: press a real key (Enter, Tab, Escape, ArrowDown, ...).
app.post("/debug/press", async (req, res) => {
  const { key } = req.body || {};
  if (!key) return res.status(400).json({ error: "key required" });
  try {
    await ensureBrowser();
    await page.keyboard.press(key);
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: hover a selector (opens hover-driven menus).
app.post("/debug/hover", async (req, res) => {
  const { selector } = req.body || {};
  if (!selector) return res.status(400).json({ error: "selector required" });
  try {
    await ensureBrowser();
    await page.hover(selector, { timeout: 8000 });
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: wait ms and return current url + optional selector state.
app.post("/debug/wait", async (req, res) => {
  const { ms, selector } = req.body || {};
  try {
    await ensureBrowser();
    await page.waitForTimeout(ms || 1000);
    const visible = selector
      ? await page.locator(selector).first().isVisible().catch(() => false)
      : null;
    res.json({ status: "ok", url: page.url(), visible });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: navigate the shared page.
app.post("/debug/navigate", async (req, res) => {
  const { url } = req.body || {};
  if (!url) return res.status(400).json({ error: "url is required" });
  // A navigate yanks the shared tab — while a publish/DM flow owns it
  // this destroys the in-flight editor (warm_linkedin_prospects killed
  // two newsletter publishes this way, 2026-12-10). Refuse politely.
  if (flowInFlight) {
    return res.status(409).json({
      error: "navigation refused — a browser flow is in flight",
      busy: true,
      url: page ? page.url() : null,
    });
  }
  try {
    await ensureBrowser();
    await navigate(url);
    res.json({ status: "ok", url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Company page
app.get("/company/:vanity", handleReadCompany);
app.post("/company/:vanity/about", handleUpdateCompanyAbout);
app.post("/company/:vanity/website", handleUpdateCompanyWebsite);
app.post("/company/:vanity/specialties", handleUpdateCompanySpecialties);
app.post("/company/:vanity/logo", handleUploadCompanyLogo);
app.post("/company/:vanity/cover", handleUploadCompanyCover);

// Posting — personal feed
// Mark long page-driving flows so /session probes degrade to a
// non-destructive cookie check instead of navigating the shared tab.
const withFlow = (fn) => async (req, res) => {
  flowInFlight = true;
  try {
    await fn(req, res);
  } finally {
    flowInFlight = false;
  }
};
app.post("/post/text", withFlow(handlePostText));
app.post("/post/image", withFlow(handlePostImage));
app.post("/post/link", withFlow(handlePostLink));

app.get("/messages", handleListMessages);
app.get("/messages/:thread_id", handleReadThread);
// Literal route before the :thread_id param — otherwise "profile" binds it.
app.post("/messages/profile/send", withFlow(handleSendProfileMessage));
app.post("/messages/:thread_id/send", withFlow(handleSendMessage));
app.post("/connect", withFlow(handleConnect));

// Posting — company page
app.post("/company/:vanity/post/text", withFlow(handleCompanyPostText));
app.post("/company/:vanity/post/image", withFlow(handleCompanyPostImage));

// ── Newsletter / long-form article publishing ──────────────────────────────
//
// LinkedIn exposes no API for newsletters — browser automation is the only
// path. Drives the article editor end-to-end:
//   1. /article/new/ editor
//   2. "Publish as" dropdown → pick the newsletter (defaults to the member's
//      first newsletter when `newsletter_name` is omitted)
//   3. Cover image upload (base64 → temp file → setInputFiles)
//   4. Title + HTML body (inserted via execCommand for real input events)
//   5. SEO title/description via the Manage panel
//   6. Publish now, or schedule via the clock dialog
//
// `dry_run: true` fills everything and stops before publishing — used by the
// backend to validate the flow end-to-end without spamming subscribers.

// LinkedIn's cover uploader opens a media-editor modal (preview +
// Edit/Delete/Next) that keeps intercepting pointer events until
// confirmed. Click its primary/confirm action until the dialog closes.
async function confirmMediaEditorModal() {
  for (let i = 0; i < 4; i++) {
    const modal = page
      .locator("#artdeco-modal-outlet [role='dialog'], #artdeco-modal-outlet")
      .last();
    if (!(await modal.isVisible().catch(() => false))) return;
    const btn = modal
      .locator(
        'button:has-text("Next"), button:has-text("Save"), button:has-text("Apply"), ' +
          'button:has-text("Done"), button:has-text("Confirm"), ' +
          'button[aria-label*="save" i], button[aria-label*="apply" i], ' +
          'button[aria-label*="done" i], button.artdeco-button--primary',
      )
      .last();
    if ((await btn.count()) === 0) return;
    await btn.click({ timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(1200);
  }
}

// A still-open media editor (or its "discard changes?" confirm,
// data-test-modal-id="article-editor-media-editor-dismiss-confirmation")
// sits in an overlay that intercepts pointer events on the editor's
// Next/publish button. Confirm/accept whatever is open so the publish
// surface becomes clickable; unsaved media edits are expendable — the
// cover was already confirmed at upload time.
async function dismissMediaEditorBlockers() {
  for (let i = 0; i < 5; i++) {
    const scope = page
      .locator(
        '[data-test-is-confirm-dialog], ' +
          '#artdeco-modal-outlet [role="dialog"], ' +
          ".artdeco-modal-overlay--is-top-layer",
      )
      .last();
    if (!(await scope.isVisible().catch(() => false))) return;
    const btn = scope
      .locator(
        'button:has-text("Discard"), button:has-text("Yes"), ' +
          'button:has-text("Delete"), button:has-text("Leave"), ' +
          'button:has-text("Confirm"), button:has-text("Save"), ' +
          'button:has-text("Done"), button:has-text("Next"), ' +
          "button.artdeco-button--primary",
      )
      .last();
    if ((await btn.count()) === 0) {
      await page.keyboard.press("Escape").catch(() => {});
      await page.waitForTimeout(500);
      continue;
    }
    await btn.click({ timeout: 4000 }).catch(() => {});
    await page.waitForTimeout(800);
  }
}

// Scan the member's recent-activity feed for an already-published /pulse/
// article carrying this exact title. Best-effort: any failure returns null
// so a first publish is never blocked by the guard itself.
async function findPublishedArticleByTitle(title) {
  try {
    const profileUrl = await resolveProfileUrl();
    if (!profileUrl) return null;
    const base = profileUrl.split("?")[0].replace(/\/+$/, "") + "/";
    const ok = await navigateAndCheck(base + "recent-activity/all/").catch(
      () => false,
    );
    if (!ok) return null;
    await page.waitForTimeout(2500);
    for (let i = 0; i < 6; i++) {
      await page.evaluate(() => window.scrollBy(0, 1400)).catch(() => {});
      await page.waitForTimeout(600);
    }
    const want = String(title || "")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
    if (want.length < 10) return null;
    const found = await page
      .evaluate((wantTitle) => {
        const norm = (s) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();
        for (const el of document.querySelectorAll('[role="listitem"]')) {
          const text = norm(el.innerText || "");
          if (!text.includes(wantTitle)) continue;
          for (const a of el.querySelectorAll("a[href]")) {
            const href = a.getAttribute("href") || "";
            if (href.includes("/pulse/")) {
              return href.startsWith("http")
                ? href
                : "https://www.linkedin.com" + href;
            }
          }
        }
        return null;
      }, want)
      .catch(() => null);
    return found;
  } catch (_) {
    return null;
  }
}

async function handleNewsletterPublish(body) {
  const {
    title,
    html_body,
    text_body,
    cover_base64,
    cover_filename,
    newsletter_name,
    seo_title,
    seo_description,
    schedule_iso,
    post_description,
    media,
    dry_run,
  } = body;

  if (!title) throw new Error("title is required");
  if (title.length > 150) throw new Error("title must be ≤ 150 chars");
  const bodyText = html_body || text_body;
  if (!bodyText) throw new Error("html_body or text_body is required");
  if (bodyText.length > 110000)
    throw new Error("body must be ≤ 110k chars (LinkedIn limit)");

  const steps = [];
  const step = (name) => {
    steps.push(name);
    agentLog("H-NL", "newsletter/publish", name, { url: page.url() });
  };

  await ensureBrowser();
  // The editor only hydrates when the feed has booted the LinkedIn app
  // first (service worker + session warm-up) — a cold /article/new/
  // document boot-loops on a blank page even headed (verified 2026-10-14).
  // auto-linkedin does the same: feed session-check → article/new.
  await navigate("https://www.linkedin.com/feed/");
  step("feed-loaded");
  await assertNotThrottled("newsletter feed");

  if (!isLinkedInPageUrl(page.url()) || page.url().includes("/login")) {
    throw new Error("Not logged in — session expired");
  }

  // Duplicate guard: a retry after a lost response, a stale-claim
  // republish, or a manual requeue must never create a second edition.
  // Look for an already-live /pulse/ article with this exact title in the
  // member's recent activity and return it instead of republishing.
  const dupUrl = await findPublishedArticleByTitle(title);
  if (dupUrl) {
    step("dedup-existing-article");
    return {
      status: "ok",
      url: dupUrl,
      article_url: dupUrl,
      steps,
      dry_run: !!dry_run,
      published: true,
      scheduled: false,
      deduplicated: true,
    };
  }

  // In-document navigation (not a fresh page.goto document) — mirrors the
  // "Write article" link path that hydrated the editor in live recon.
  await page
    .evaluate(() => {
      location.href = "https://www.linkedin.com/article/new/";
    })
    .catch(() => {});
  step("editor-nav");
  await page.waitForTimeout(4000).catch(() => {});

  // 2026-11-24: for members who own a newsletter, bare /article/new/ can
  // redirect (sometimes mid-edit) to the newsletter admin page. The stable
  // entry is that page's "Create new edition" button, which lands on an
  // /article/new/?author=… URL that does not bounce.
  if (newsletter_name !== "individual" && page.url().includes("/newsletters/")) {
    const cne = await findElement(
      [
        'button:has-text("Create new edition")',
        'a:has-text("Create new edition")',
      ],
      { timeout: 10000 },
    );
    if (cne) {
      await cne.click();
      step("create-new-edition");
      await page.waitForTimeout(3000);
    }
  }

  const EDITOR_SEL =
    'div.ProseMirror[contenteditable="true"], div[contenteditable="true"][aria-label*="Article editor"]';
  // First cold boot can exceed 240s while the Aero bundles fetch; the second
  // attempt runs against warm HTTP cache and hydrates fast (verified live:
  // cold failed at 240s, warm found instantly). Retry-nav once before
  // declaring the editor dead.
  const waitForEditor = async () => {
    const deadline = Date.now() + 240000;
    while (Date.now() < deadline) {
      for (const p of context.pages()) {
        try {
          if (p.url().includes("/article/new") && (await p.$(EDITOR_SEL))) {
            page = p;
            wirePage(p);
            return true;
          }
        } catch (_) {
          /* page mid-navigation */
        }
      }
      await page.waitForTimeout(3000).catch(() => {});
    }
    return false;
  };
  let editorFound = await waitForEditor();
  if (!editorFound) {
    step("editor-cold-timeout-retry");
    for (const p of context.pages()) {
      try {
        if (p.url().includes("/article/new")) await p.reload().catch(() => {});
      } catch (_) {}
    }
    editorFound = await waitForEditor();
  }
  if (!editorFound) {
    const shot = await page.screenshot({ type: "png" }).catch(() => null);
    const shotPath = shot
      ? saveDebugScreenshot(shot, "article-editor-dead")
      : null;
    throw new Error(
      `Article editor did not render within 240s${shotPath ? ` (screenshot: ${shotPath})` : ""}`,
    );
  }
  await page.waitForTimeout(2000);
  step("editor-ready");

  // The article editor can bounce the tab to the member activity page
  // mid-flow (observed 2026-12-10: after media-1 the SPA navigated to
  // /in/<member>/recent-activity/all/ and every later step failed).
  // goBack() restores the SPA editor state with the auto-saved draft;
  // a fresh /article/new load may not resume it, so goto is the fallback.
  const editorUrl = page.url();
  const ensureEditor = async () => {
    const alive = async () => {
      try {
        return page.url().includes("/article") && !!(await page.$(EDITOR_SEL));
      } catch (_) {
        return false;
      }
    };
    if (await alive()) return true;
    agentLog("H-NL", "newsletter/publish", "editor lost — recovering", {
      url: page.url(),
    });
    steps.push("editor-lost-recover");
    await page.goBack({ waitUntil: "domcontentloaded" }).catch(() => {});
    await page.waitForTimeout(3000);
    if (await alive()) return true;
    await page.goto(editorUrl, { waitUntil: "domcontentloaded" }).catch(() => {});
    const deadline = Date.now() + 120000;
    while (Date.now() < deadline) {
      if (await alive()) {
        await page.waitForTimeout(2000);
        return true;
      }
      await page.waitForTimeout(3000).catch(() => {});
    }
    return false;
  };

  // ── 1. Newsletter scope ────────────────────────────────────────────────
  // The top-left dropdown already displays "<member name> / <newsletter>".
  // Only intervene when the wanted newsletter is not the selected one.
  if (newsletter_name !== "individual") {
    const wanted = (newsletter_name || "Cloudless Build Log").toLowerCase();
    const scopeBtn = page
      .locator(".artdeco-dropdown__trigger")
      .filter({ hasText: /Themistoklis|Build Log|newsletter|Publish/i })
      .first();
    const current = ((await scopeBtn.innerText().catch(() => "")) || "")
      .toLowerCase();
    if (current.includes(wanted)) {
      step("newsletter-already-selected");
    } else {
      const opened = await scopeBtn
        .click()
        .then(() => true)
        .catch(() => false);
      if (opened) {
        await page.waitForTimeout(1200);
        const option = await findElement(
          [
            `.artdeco-dropdown__content *:has-text("${wanted}")`,
            `[role="menu"] *:has-text("${wanted}")`,
            `[role="listbox"] *:has-text("${wanted}")`,
          ],
          { timeout: 5000 },
        );
        if (option) {
          await option.click();
          await page.waitForTimeout(1500);
          step("newsletter-selected");
        } else {
          agentLog(
            "H-NL",
            "newsletter/publish",
            "newsletter option not found in dropdown",
            { wanted },
          );
          await page.keyboard.press("Escape");
        }
      } else {
        agentLog("H-NL", "newsletter/publish", "no scope dropdown found", {});
      }
    }
  }

  // ── 2. Cover image (base64 → temp file → filechooser) ───────────────────
  // Verified: the "Upload from computer" button (aria-label) opens a native
  // file chooser — no persistent <input type=file> exists in the DOM.
  let coverTmp = null;
  if (cover_base64) {
    coverTmp = bufferToTempFile(
      Buffer.from(cover_base64, "base64"),
      cover_filename || "cover.jpg",
    );
    const uploadBtn = await findElement(
      [
        'button[aria-label="Upload from computer"]',
        'button:has-text("Upload from computer")',
        'button[aria-label*="Upload"]',
        'button[aria-label*="cover"]',
      ],
      { timeout: 5000 },
    );
    if (uploadBtn) {
      try {
        const [chooser] = await Promise.all([
          page.waitForEvent("filechooser", { timeout: 8000 }),
          uploadBtn.click(),
        ]);
        await chooser.setFiles(coverTmp);
        await page.waitForTimeout(4000);
        await confirmMediaEditorModal();
        step("cover-uploaded");
      } catch (_) {
        // Fallback: a hidden input[type=file] may exist after the click.
        const fi = await findElement(['input[type="file"]'], {
          timeout: 4000,
          visible: false,
        });
        if (fi) {
          await fi.setInputFiles(coverTmp);
          await page.waitForTimeout(4000);
          await confirmMediaEditorModal();
          step("cover-uploaded");
        } else {
          agentLog("H-NL", "newsletter/publish", "cover upload control not found", {});
        }
      }
    } else {
      agentLog("H-NL", "newsletter/publish", "cover upload button not found", {});
    }
  }

  // ── 3. Title — verified: textarea[placeholder="Title"] ─────────────────
  const titleInput = await findElement(
    [
      'textarea[placeholder="Title"]',
      'input[placeholder="Title"]',
      'input[aria-label="Title"]',
      'h1[contenteditable="true"]',
      'input[name*="title"]',
    ],
    { timeout: 10000 },
  );
  if (!titleInput) throw new Error("Could not locate the title field [steps: " + steps.join(">") + " @ " + page.url().slice(0, 90) + "]");
  await titleInput.click();
  await page.keyboard.type(title, { delay: 12 });
  step("title-filled");

  // ── 4. Body — verified: div.ProseMirror[contenteditable="true"] ────────
  // execCommand insertHTML fires real input events so the editor's state
  // stays in sync; typing 1.5k words char-by-char is slow and loses
  // structure.
  const bodyEditor = await findElement(
    [
      'div.ProseMirror[contenteditable="true"]',
      'div[contenteditable="true"][aria-label*="Article editor"]',
      '[data-placeholder*="Write"][contenteditable="true"]',
      'div[contenteditable="true"][role="textbox"]',
      '[contenteditable="true"]',
    ],
    { timeout: 8000 },
  );
  if (!bodyEditor) throw new Error("Could not locate the body editor");
  await bodyEditor.click();
  // LinkedIn's article editor enforces Trusted Types — execCommand
  // ("insertHTML", str) throws "requires 'TrustedHTML' assignment". A real
  // clipboard paste is the preferred path anyway: the editor's native paste
  // handler builds proper ProseMirror doc nodes. Fall back to a TrustedHTML
  // -wrapped insertHTML, then a raw string for builds without the policy.
  const insertHtml =
    html_body ||
    text_body
      .split(/\n{2,}/)
      .map((p) => `<p>${p.replace(/</g, "&lt;").replace(/\n/g, "<br>")}</p>`)
      .join("");
  let bodyInserted = false;
  try {
    await page
      .context()
      .grantPermissions(["clipboard-read", "clipboard-write"], {
        origin: "https://www.linkedin.com",
      });
    await page.evaluate(async (html) => {
      await navigator.clipboard.write([
        new ClipboardItem({
          "text/html": new Blob([html], { type: "text/html" }),
        }),
      ]);
    }, insertHtml);
    await bodyEditor.click();
    await page.keyboard.press("Control+V");
    await page.waitForTimeout(1200);
    bodyInserted =
      (await bodyEditor.evaluate((el) => el.innerText.trim().length)) > 0;
    if (bodyInserted) step("body-pasted");
  } catch (err) {
    agentLog(
      "H-NL",
      "newsletter/publish",
      `clipboard paste unavailable (${err.message}) — falling back to insertHTML`,
    );
  }
  if (!bodyInserted) {
    const inserted = await page.evaluate((html) => {
      const toTrusted = (s) => {
        for (const name of ["linkedin-newsletter", "default"]) {
          try {
            const policy = window.trustedTypes?.createPolicy?.(name, {
              createHTML: (x) => x,
            });
            if (policy) return policy.createHTML(s);
          } catch {
            /* name disallowed — try the next */
          }
        }
        return s; // no Trusted Types enforcement on this build
      };
      return document.execCommand("insertHTML", false, toTrusted(html));
    }, insertHtml);
    if (!inserted) throw new Error("Body insertion failed (insertHTML rejected)");
    step("body-inserted");
  }
  await page.waitForTimeout(1500);
  step("body-filled");

  // ── 4b. Inline media — toolbar "Add image or video" dialog ─────────────
  // `media` is [{type:"image"|"video", base64?, url?, filename?}] appended
  // at the end of the article body. Verified 2026-11-24: the toolbar's
  // image icon opens an "Add image or video" dialog whose hidden
  // input[type=file] accepts images AND video/* (mp4/webm/mov…). Items
  // that fail are logged and skipped — media never blocks the publish.
  if (Array.isArray(media) && media.length) {
    for (const [i, m] of media.entries()) {
      let mediaTmp = null;
      try {
        // Resolve bytes: base64 payload wins; otherwise fetch the URL here
        // (the sidecar has network — backend passes public URLs only).
        let buf = null;
        let fname = m.filename || `media-${i + 1}`;
        if (m.base64) {
          buf = Buffer.from(m.base64, "base64");
        } else if (m.url) {
          // Manual redirect following — every hop is re-validated so a
          // public URL can't bounce the fetch to an internal target.
          let fetchUrl = await assertPublicMediaUrl(String(m.url));
          let resp = null;
          for (let hop = 0; hop < 6; hop++) {
            resp = await fetch(fetchUrl, {
              redirect: "manual",
              signal: AbortSignal.timeout(60000),
            });
            if (resp.status < 300 || resp.status >= 400) break;
            const loc = resp.headers.get("location");
            if (!loc) break;
            fetchUrl = await assertPublicMediaUrl(new URL(loc, fetchUrl).toString());
          }
          if (!resp) throw new Error("media fetch failed");
          if (!resp.ok) throw new Error(`media fetch ${resp.status}`);
          buf = Buffer.from(await resp.arrayBuffer());
          try {
            fname = m.filename || path.basename(new URL(m.url).pathname) || fname;
          } catch (_) {}
        }
        if (!buf || !buf.length) throw new Error("media item needs base64 or url");
        mediaTmp = bufferToTempFile(buf, fname);
        if (!(await ensureEditor())) {
          throw new Error("article editor lost and could not be recovered");
        }

        // Focus the end of the body so media appends after the text.
        await bodyEditor.click().catch(() => {});
        await page.keyboard.press("Control+End").catch(() => {});
        await page.waitForTimeout(500);

        const imgBtn = await findElement(
          [
            'button.scaffold-formatted-text-editor-icon-button:has(svg[data-test-icon="image-medium"])',
            'button:has(svg[data-test-icon="image-medium"])',
          ],
          { timeout: 6000 },
        );
        if (!imgBtn) throw new Error("image/video insert button not found");
        await imgBtn.click();
        // The "Add image or video" dialog can take a few seconds to mount —
        // poll rather than fixed-sleep.
        let dlgOpen = false;
        for (let t = 0; t < 20 && !dlgOpen; t++) {
          dlgOpen = await page
            .evaluate(
              () =>
                !!document.querySelector(
                  '[role="dialog"] input[type="file"]',
                ),
            )
            .catch(() => false);
          if (!dlgOpen) await page.waitForTimeout(500);
        }
        if (!dlgOpen) throw new Error("media dialog did not open");

        // The dialog renders a hidden input[type=file] — set it directly.
        const fi = await findElement(
          ['[role="dialog"] input[type="file"]'],
          { timeout: 3000, visible: false },
        );
        if (fi) {
          await fi.setInputFiles(mediaTmp);
        } else {
          const up = await findElement(
            ['button:has-text("Upload from computer")'],
            { timeout: 5000 },
          );
          if (!up) throw new Error("media upload control not found");
          const [chooser] = await Promise.all([
            page.waitForEvent("filechooser", { timeout: 8000 }),
            up.click(),
          ]);
          await chooser.setFiles(mediaTmp);
        }

        // Verified 2026-11-24 live: after the file is set the dialog shows
        // the preview with Next enabled — the media node only lands in
        // ProseMirror AFTER clicking Next (upload-first-then-confirm, like
        // the cover flow). Video can sit in a processing step longer.
        const isVideo = (m.type || "").toLowerCase() === "video";
        const deadline = Date.now() + (isVideo ? 300000 : 90000);
        let confirmed = false;
        while (Date.now() < deadline) {
          const state = await page
            .evaluate(() => {
              const node = document.querySelector(
                ".ProseMirror figure, .ProseMirror video, .ProseMirror img, " +
                  ".ProseMirror iframe, .ProseMirror [data-media], " +
                  ".ProseMirror [class*='media']",
              );
              const dlg = document.querySelector('[role="dialog"]');
              const btn = dlg
                ? [...dlg.querySelectorAll("button")].find((b) =>
                    /^(next|apply|done|save)$/i.test(
                      (b.innerText || "").trim(),
                    ),
                  )
                : null;
              return {
                inDoc: !!node,
                dlgOpen: !!dlg,
                canConfirm: !!(btn && !btn.disabled),
              };
            })
            .catch(() => ({ inDoc: false, dlgOpen: false, canConfirm: false }));
          if (state.inDoc) { confirmed = true; break; }
          if (state.dlgOpen && state.canConfirm) {
            const btn = await findElement(
              [
                '[role="dialog"] button:has-text("Next")',
                '[role="dialog"] button:has-text("Apply")',
                '[role="dialog"] button:has-text("Done")',
                '[role="dialog"] button:has-text("Save")',
              ],
              { timeout: 1500 },
            );
            if (btn) await btn.click().catch(() => {});
          }
          await page.waitForTimeout(2500);
        }
        if (!confirmed)
          throw new Error(`${m.type || "media"} did not land in the article`);
        step(`media-${i + 1}-uploaded`);
      } catch (err) {
        agentLog(
          "H-NL",
          "newsletter/publish",
          `media ${i + 1} failed: ${err.message}`,
          {},
        );
        // Surface the reason in steps — agentLog is a stub here.
        steps.push(
          `media-${i + 1}-failed:${String(err.message || err).slice(0, 80)}`,
        );
        // Dismiss any half-open dialog so the next step starts clean —
        // Escape does not close this dialog; its "Dismiss" button does.
        const dismiss = await findElement(
          [
            '[role="dialog"] button:has-text("Dismiss")',
            '[role="dialog"] button[aria-label*="Dismiss"]',
          ],
          { timeout: 2000 },
        );
        if (dismiss) await dismiss.click().catch(() => {});
        await page.keyboard.press("Escape").catch(() => {});
        await page.waitForTimeout(500);
      } finally {
        cleanupTempFile(mediaTmp);
      }
    }
    step("media-done");
  }

  // ── 5. SEO fields — verified: Manage menu → Settings → seoTitle/seoDescription
  if (seo_title || seo_description) {
    const manage = await findAndClick(
      ['button[aria-label="Manage menu"]', 'button:has-text("Manage")'],
      { retries: 1, settleMs: 1000 },
    );
    if (manage) {
      const settingsItem = await findElement(
        [
          '.artdeco-dropdown__content li:has-text("Settings")',
          '.artdeco-dropdown__content *:has-text("Settings")',
          '[role="menu"] *:has-text("Settings")',
        ],
        { timeout: 4000 },
      );
      if (settingsItem) {
        await settingsItem.click();
        await page.waitForTimeout(1500);
        const dlg = 'div[role="dialog"] ';
        if (seo_title) {
          const f = await findElement(
            [`${dlg}input[name="seoTitle"]`, `${dlg}input[placeholder*="title"]`],
            { timeout: 4000 },
          );
          if (f) await f.fill(seo_title);
        }
        if (seo_description) {
          const f = await findElement(
            [
              `${dlg}textarea[name="seoDescription"]`,
              `${dlg}textarea[placeholder*="article"]`,
            ],
            { timeout: 4000 },
          );
          if (f) await f.fill(seo_description);
        }
        const saved = await findAndClick(
          [`${dlg}button:has-text("Save")`],
          { retries: 0, settleMs: 1200 },
        );
        if (!saved) await page.keyboard.press("Escape").catch(() => {});
        step("seo-set");
      } else {
        agentLog("H-NL", "newsletter/publish", "Settings menu item not found", {});
        await page.keyboard.press("Escape").catch(() => {});
      }
    } else {
      agentLog("H-NL", "newsletter/publish", "Manage menu not found", {});
    }
  }

  const result = {
    status: "ok",
    url: page.url(),
    steps,
    dry_run: !!dry_run,
    published: false,
    scheduled: false,
  };

  if (dry_run) {
    return result;
  }

  if (!(await ensureEditor())) {
    throw new Error("article editor lost before publish step");
  }

  // ── 6. Publish / schedule ───────────────────────────────────────────────
  // Verified: the "Next" button (.article-editor-nav__publish) NAVIGATES to
  // a publish-review surface — it does not open a same-page dialog.
  const nextBtn = await findElement(
    [
      ".article-editor-nav__publish",
      'button:has-text("Next")',
      'button[aria-label*="Next"]',
    ],
    { timeout: 10000 },
  );
  if (!nextBtn) throw new Error("Could not find the Next/publish button [steps: " + steps.join(">") + " @ " + page.url().slice(0, 90) + "]");
  // An un-dismissed media editor re-arms a confirm dialog on navigation —
  // clear overlays before the click and retry once if it pops mid-click.
  await dismissMediaEditorBlockers();
  let nextClicked = await nextBtn
    .click({ timeout: 20000 })
    .then(() => true)
    .catch(() => false);
  if (!nextClicked) {
    await dismissMediaEditorBlockers();
    nextClicked = await nextBtn
      .click({ timeout: 20000 })
      .then(() => true)
      .catch(() => false);
  }
  if (!nextClicked) {
    const shot = await page.screenshot({ type: "png" }).catch(() => null);
    const shotPath = shot ? saveDebugScreenshot(shot, "article-next-blocked") : null;
    throw new Error(
      `Next/publish button stayed unclickable — modal overlay persists${shotPath ? ` (screenshot: ${shotPath})` : ""} [steps: ${steps.join(">")} @ ${page.url().slice(0, 90)}]`,
    );
  }
  // "Next" either navigates to a review page OR opens the companion-post
  // share modal in-place ("Create post modal", same URL — observed
  // 2026-12-10). waitForNavigation alone times out on the modal path.
  await Promise.race([
    page.waitForNavigation({ timeout: 30000 }).catch(() => {}),
    page
      .waitForSelector('[role="dialog"] .share-actions__primary-action, [role="dialog"] .ql-editor', {
        timeout: 30000,
      })
      .catch(() => {}),
  ]);
  await page.waitForTimeout(4000);
  step("review-page");
  await assertNotThrottled("newsletter review page");

  // The review surface shows the companion feed-post field, a schedule
  // clock, and the final Publish/Schedule button.
  if (post_description) {
    const descEditor = await findElement(
      [
        '[role="dialog"] .ql-editor[contenteditable="true"]',
        '[aria-label="Text editor for creating content"]',
        '[contenteditable="true"][aria-label*="post"]',
        '[contenteditable="true"][data-placeholder*="share"]',
        '[contenteditable="true"][data-placeholder*="post"]',
        '[contenteditable="true"][data-placeholder*="newsletter"]',
        'div[role="dialog"] [contenteditable="true"]',
        "textarea",
        '[contenteditable="true"]',
      ],
      { timeout: 8000 },
    );
    if (descEditor) {
      await descEditor.click();
      await page.keyboard.type(post_description, { delay: 8 });
      await page.waitForTimeout(800);
      step("post-description-set");
    }
  }

  if (schedule_iso) {
    const clock = await findAndClick(
      [
        'button[aria-label*="Schedule"]',
        'button[aria-label*="clock"]',
        'button:has-text("Schedule")',
      ],
      { retries: 1 },
    );
    if (clock) {
      const dt = new Date(schedule_iso);
      const dateField = await findElement(
        [
          'input[type="date"]',
          'input[aria-label*="date"]',
          'input[placeholder*="Date"]',
        ],
        { timeout: 4000 },
      );
      if (dateField) {
        const pad = (n) => String(n).padStart(2, "0");
        await dateField.fill(
          `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`,
        );
      }
      const timeField = await findElement(
        [
          'input[type="time"]',
          'input[aria-label*="time"]',
          'input[placeholder*="Time"]',
        ],
        { timeout: 3000 },
      );
      if (timeField) {
        const pad = (n) => String(n).padStart(2, "0");
        await timeField.fill(`${pad(dt.getHours())}:${pad(dt.getMinutes())}`);
      }
      await findAndClick(
        ['button:has-text("Next")', 'button:has-text("Done")'],
        { retries: 1 },
      );
      step("scheduled-time-set");
      result.scheduled = true;
    }
  }

  // Give the share modal / review surface a moment to finish rendering —
  // the Publish button can lag the dialog by several seconds.
  await page
    .waitForSelector(
      '[role="dialog"] .share-actions__primary-action, [role="dialog"] button:has-text("Publish")',
      { timeout: 20000 },
    )
    .catch(() => {});
  const confirmBtn = await findElement(
    [
      ".share-actions__primary-action",
      '[role="dialog"] .share-actions__primary-action',
      'button.share-publish-actions__publish-btn',
      'button:has-text("Publish")',
      'button:has-text("Schedule")',
      'button[aria-label*="Publish"]',
    ],
    { timeout: 15000 },
  );
  if (!confirmBtn) {
    await assertNotThrottled("newsletter publish confirm");
    const shot = await page.screenshot({ type: "png" }).catch(() => null);
    const shotPath = shot
      ? saveDebugScreenshot(shot, "article-publish-dead")
      : null;
    throw new Error(
      `Could not find the final Publish/Schedule button${shotPath ? ` (screenshot: ${shotPath})` : ""} [steps: ${steps.join(">")} @ ${page.url().slice(0, 90)}]`,
    );
  }
  await confirmBtn.click();
  await page.waitForTimeout(5000);
  step("published");
  result.published = true;

  // Best-effort: capture the published article URL — the review surface
  // navigates to the live /pulse/ article after publishing.
  await page.waitForTimeout(3000);
  const currentUrl = page.url();
  if (currentUrl.includes("/pulse/")) result.article_url = currentUrl;
  return result;
}

// Newsletter / long-form article publishing — no LinkedIn API exists for
// newsletters, so the browser is the only path. Drives the article editor:
// pick newsletter edition, cover, title, HTML body, SEO fields, schedule.
app.post("/newsletter/publish", withFlow(async (req, res) => {
  try {
    res.json(await handleNewsletterPublish(req.body || {}));
  } catch (err) {
    agentLog("H-NL", "newsletter/publish", "failed", { error: err.message });
    res.status(500).json({ error: err.message });
  }
}));

// Debug: screenshot
app.get("/screenshot", async (req, res) => {
  try {
    await ensureBrowser();
    const buf = await page.screenshot({ type: "png" });
    res.set("Content-Type", "image/png");
    res.send(buf);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: page text
app.get("/debug/page-text", async (req, res) => {
  try {
    await ensureBrowser();
    const text = await page.innerText("body");
    const url = page.url();
    res.json({ url, text: text.substring(0, 2000) });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: form HTML
app.get("/debug/form-html", async (req, res) => {
  try {
    await ensureBrowser();
    const html = await page.evaluate(() => {
      // Get ALL inputs on the page, not just inside forms
      const inputs = Array.from(
        document.querySelectorAll('input, button[type="submit"], button'),
      ).map((el) => ({
        tag: el.tagName,
        type: el.type || "",
        id: el.id || "",
        name: el.name || "",
        value: el.value ? el.value.substring(0, 20) : "",
        visible: el.offsetParent !== null,
        display: window.getComputedStyle(el).display,
        className: (el.className || "").substring(0, 50),
        autocomplete: el.autocomplete || "",
        ariaLabel: el.getAttribute("aria-label") || "",
        text: el.innerText ? el.innerText.substring(0, 30) : "",
      }));
      return JSON.stringify(inputs, null, 2);
    });
    const url = page.url();
    res.json({ url, form: html });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// ── Debug helpers (for admin dashboard navigation) ────────────────────────
app.post("/debug/mouse", async (req, res) => {
  const { x, y, action } = req.body || {};
  if (x === undefined || y === undefined) return res.status(400).json({ error: "x,y required" });
  try {
    await ensureBrowser();
    if (action === "wheel") await page.mouse.wheel(0, x);
    else await page.mouse.click(Number(x), Number(y));
    res.json({ status: "ok" });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get("/debug/screenshot", async (req, res) => {
  try {
    await ensureBrowser();
    await page.screenshot({ path: "/data/debug-shot.png", fullPage: !!req.query.full });
    res.json({ status: "ok", path: "/data/debug-shot.png", url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.post("/debug/navigate", async (req, res) => {
  try {
    const { url } = req.body;
    if (!url) return res.status(400).json({ error: "url is required" });
    await ensureBrowser();
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
    await page.waitForTimeout(2000);
    res.json({ status: "ok", url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get("/debug/buttons", async (req, res) => {
  try {
    await ensureBrowser();
    const buttons = await page.evaluate(() => {
      const els = document.querySelectorAll(
        'button, a, div[role="button"], span[role="button"]',
      );
      const results = [];
      for (const e of els) {
        const text = (e.textContent || "").trim().substring(0, 80);
        const aria = e.getAttribute("aria-label");
        if (text || aria) {
          results.push({
            tag: e.tagName,
            text,
            ariaLabel: aria,
            href: e.href || null,
          });
        }
      }
      return results.slice(0, 50);
    });
    res.json({ status: "ok", buttons });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get("/debug/screenshot", async (req, res) => {
  try {
    await ensureBrowser();
    const buf = await page.screenshot({ fullPage: false });
    res.set("Content-Type", "image/png");
    res.send(buf);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Export ALL context cookies (including httpOnly, cross-domain).
app.get("/debug/all-cookies", async (req, res) => {
  try {
    if (!context) return res.status(500).json({ error: "no context" });
    const domainFilter = req.query.domain;
    const cookies = await context.cookies();
    const result = {};
    for (const c of cookies) {
      if (domainFilter && c.domain && !c.domain.includes(domainFilter))
        continue;
      result[c.name] = c.value;
    }
    res.json({
      status: "ok",
      count: Object.keys(result).length,
      cookies: result,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

async function handleListMessages(req, res) {
  try {
    await ensureBrowser();
    await navigate("https://www.linkedin.com/messaging/", 30000);
    await page.waitForTimeout(3000);

    for (let i = 0; i < 3; i++) {
      await page.evaluate(() => {
        const list = document.querySelector(
          '[role="list"], .msg-conversations-container, .msg-list',
        );
        if (list) list.scrollBy(0, 500);
      });
      await page.waitForTimeout(500);
    }

    const conversations = await page.evaluate(() => {
      const items = document.querySelectorAll(
        '[role="listitem"], .msg-conversation-listitem, li[class*="conversation"]',
      );
      const results = [];
      for (const item of items) {
        const nameEl = item.querySelector(
          'a[href*="/messaging/thread"], .msg-conversation-listitem__link, h3, [class*="participant-name"]',
        );
        const name = nameEl ? nameEl.innerText.trim() : "";
        const previewEl = item.querySelector(
          '.msg-conversation-card__message-snippet, p, [class*="snippet"]',
        );
        const preview = previewEl ? previewEl.innerText.trim() : "";
        const linkEl = item.querySelector('a[href*="/messaging/thread"]');
        const threadUrl = linkEl ? linkEl.getAttribute("href") : "";
        const threadId = threadUrl
          ? (threadUrl.match(/thread:(\d+)/) || [])[1] || threadUrl
          : "";
        const unreadEl = item.querySelector(
          '[class*="unread"], .msg-conversation-listitem__unread-count',
        );
        const unread = unreadEl ? unreadEl.innerText.trim() : "";
        const timeEl = item.querySelector('time, [class*="time"]');
        const time = timeEl ? timeEl.innerText.trim() : "";
        if (name) {
          results.push({
            name,
            preview,
            thread_id: threadId,
            thread_url: threadUrl,
            unread,
            time,
          });
        }
      }
      return results;
    });

    agentLog("H-B", "handleListMessages", "listed conversations", {
      count: conversations.length,
      url: page.url(),
    });
    res.json({ status: "ok", conversations, count: conversations.length });
  } catch (err) {
    agentLog("H-B", "handleListMessages", "error", {
      error: String(err.message || err).slice(0, 300),
      code: err.code || null,
    });
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res
      .status(status)
      .json({ error: err.message, code: err.code || "MESSAGES_ERROR" });
  }
}

async function handleReadThread(req, res) {
  const { thread_id } = req.params;
  if (!thread_id)
    return res.status(400).json({ error: "thread_id is required" });
  try {
    await ensureBrowser();
    const url = `https://www.linkedin.com/messaging/thread/${thread_id}/`;
    await navigate(url, 30000);
    await page.waitForTimeout(3000);

    const msgContainer = await page.$(
      '[class*="msg-s-message-list"], [role="log"], .msg-s-message-list',
    );
    if (msgContainer) {
      for (let i = 0; i < 3; i++) {
        await msgContainer.evaluate((el) => {
          el.scrollTop = 0;
        });
        await page.waitForTimeout(500);
      }
    }

    const messages = await page.evaluate(() => {
      const msgEls = document.querySelectorAll(
        '[class*="msg-s-message"], [class*="message-item"], li[class*="msg-s-message-list__event"]',
      );
      const results = [];
      let currentSender = "";
      for (const el of msgEls) {
        const senderEl = el.querySelector(
          '[class*="msg-s-message-group__name"], [class*="actor-name"], h3, h4',
        );
        const sender = senderEl ? senderEl.innerText.trim() : currentSender;
        if (sender) currentSender = sender;
        const textEl = el.querySelector(
          '[class*="msg-s-message-list__event-message"], p, [class*="message-text"]',
        );
        const text = textEl ? textEl.innerText.trim() : el.innerText.trim();
        const timeEl = el.querySelector('time, [class*="time"]');
        const time = timeEl ? timeEl.innerText.trim() : "";
        if (text) {
          results.push({ sender: sender || "unknown", text, time });
        }
      }
      return results;
    });

    res.json({ status: "ok", thread_id, messages, count: messages.length });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res
      .status(status)
      .json({ error: err.message, code: err.code || "THREAD_ERROR" });
  }
}

// ── Voyager helpers for the nurture lanes ──────────────────────────────────
// This browser gets LinkedIn's LITE render (no hydrated SPA), so DOM-driven
// DM/invite flows are unreliable. The internal voyager API works — resolve
// the member's fsd_profile URN + relationship via identity/dash/profiles,
// then POST the documented internal send endpoints.

function _vanityOf(profile_url, vanity) {
  if (vanity) return vanity;
  const m = (profile_url || "").match(/\/in\/([^/?#]+)/);
  return m ? decodeURIComponent(m[1]) : null;
}

async function _csrfToken() {
  const cookies = await context.cookies("https://www.linkedin.com");
  return (cookies.find((c) => c.name === "JSESSIONID")?.value || "").replace(
    /"/g,
    "",
  );
}

const VOYAGER_HEADERS = (csrf) => ({
  "csrf-token": csrf,
  "x-restli-protocol-version": "2.0.0",
  "x-li-lang": "en_US",
  accept: "application/vnd.linkedin.normalized+json+2.1",
});

async function _resolveMember(vanity, csrf) {
  return page.evaluate(
    async ({ vanity, headers }) => {
      const resp = await fetch(
        `https://www.linkedin.com/voyager/api/identity/dash/profiles?q=memberIdentity&memberIdentity=${encodeURIComponent(vanity)}&decorationId=com.linkedin.voyager.dash.deco.identity.profile.WebTopCardCore-16`,
        { headers, credentials: "include" },
      );
      const t = await resp.text();
      const urn =
        t.match(/urn:li:fsd_profile:[A-Za-z0-9_-]+/)?.[0] || null;
      const dist =
        t.match(/"(?:memberDistance|distance)":"?([A-Z_0-9]+)"?/i)?.[1] ||
        null;
      return { status: resp.status, urn, distance: dist };
    },
    { vanity, headers: VOYAGER_HEADERS(csrf) },
  );
}

async function _linkedinPage() {
  await ensureBrowser();
  // fetch() needs a same-origin document — park on /feed/ if the current
  // page is a blank/error shell.
  const url = page.url();
  if (!url.startsWith("https://www.linkedin.com/")) {
    await navigate("https://www.linkedin.com/feed/", 30000);
  }
}

// Newsletter nurture: DM a member profile. 1st-degree only in practice —
// non-connections get a message-request at best. Uses the internal
// voyagerMessagingDashMessengerMessages createMessage endpoint with
// hostRecipientUrns[] (auto-creates the conversation). `dry_run: true`
// resolves the recipient but never POSTs. `visit: false` skips the
// profile navigation (the view itself is a soft nurture touch).
async function handleSendProfileMessage(req, res) {
  const { profile_url, vanity, text, dry_run, visit } = req.body || {};
  const slug = _vanityOf(profile_url, vanity);
  const url = profile_url || (slug ? `https://www.linkedin.com/in/${slug}/` : null);
  if (!url)
    return res
      .status(400)
      .json({ error: "profile_url or vanity is required" });
  if (!text) return res.status(400).json({ error: "text is required" });
  try {
    await _linkedinPage();
    const csrf = await _csrfToken();
    if (!csrf) {
      return res
        .status(401)
        .json({ error: "No JSESSIONID — session expired", code: "NO_CSRF" });
    }
    if (visit !== false) {
      try {
        await navigate(url, 30000);
        await page.waitForTimeout(2000);
      } catch (_) {
        // Vanity slugs like /in/12345678/ sometimes abort the nav — the
        // identity API can still resolve them, so a failed visit is
        // non-fatal.
      }
    }

    const member = await _withCtxRetry(() => _resolveMember(slug, csrf));
    if (!member.urn) {
      return res.status(404).json({
        error: `Could not resolve profile ${slug} (identity API ${member.status})`,
        code: "NO_RECIPIENT",
      });
    }
    const recipientUrn = member.urn;

    if (dry_run) {
      return res.json({
        status: "ok",
        dry_run: true,
        sent: false,
        profile_url: url,
        recipient: recipientUrn,
        distance: member.distance,
        text,
      });
    }

    // Stable per-request token generated ONCE outside the retry loop —
    // if the first POST lands server-side but the evaluate dies to a
    // navigation, the retried POST carries the same originToken and
    // LinkedIn dedupes it instead of double-sending.
    const originToken = require("node:crypto").randomUUID();
    const apiResult = await _withCtxRetry(() => page.evaluate(
      async ({ recipientUrn, text, csrf, originToken }) => {
        const headers = {
          "csrf-token": csrf,
          "x-restli-protocol-version": "2.0.0",
          "x-li-lang": "en_US",
          "content-type": "application/json",
          accept: "application/vnd.linkedin.normalized+json+2.1",
        };
        // Sender mailbox URN — the ACoA… id is shared between fs_miniProfile
        // and fsd_profile URN types.
        let mailboxUrn = null;
        const me = await fetch("https://www.linkedin.com/voyager/api/me", {
          headers,
          credentials: "include",
        });
        if (me.ok) {
          const meJson = await me.json().catch(() => ({}));
          const ref =
            meJson?.data?.["*miniProfile"] ||
            meJson?.miniProfile?.entityUrn ||
            "";
          const id = ref.match(/[A-Za-z0-9_-]+$/);
          if (id) mailboxUrn = `urn:li:fsd_profile:${id[0]}`;
        }
        if (!mailboxUrn) {
          return { status: 0, body: "could not resolve sender mailbox URN" };
        }
        // createMessage with hostRecipientUrns[] — the shape LinkedIn's own
        // frontend POSTs for a brand-new 1:1 conversation (auto-creates the
        // msg_conversation; works for existing threads too). Payload +
        // headers mirror mautrix/linkedin NewChat: trackingId is REQUIRED
        // and content-type is text/plain;charset=UTF-8.
        const pageInstance =
          "urn:li:page:d_flagship3_messaging;" +
          btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(16))))
            .replace(/=+$/, "") + "==";
        const resp = await fetch(
          "https://www.linkedin.com/voyager/api/voyagerMessagingDashMessengerMessages?action=createMessage",
          {
            method: "POST",
            headers: {
              ...headers,
              "content-type": "text/plain;charset=UTF-8",
              referer: "https://www.linkedin.com/messaging/",
              "x-li-page-instance": pageInstance,
              "x-li-track": JSON.stringify({
                clientVersion: "1.13.3654",
                mpVersion: "1.13.3654",
                osName: "web",
                timezoneOffset: -180,
                timezone: "Europe/Athens",
                deviceFormFactor: "DESKTOP",
                mpName: "voyager-web",
                displayDensity: 1,
                displayWidth: 1920,
                displayHeight: 1080,
              }),
            },
            credentials: "include",
            body: JSON.stringify({
              message: {
                body: { attributes: [], text },
                originToken,
                renderContentUnions: [],
              },
              mailboxUrn,
              trackingId: Array.from(
                crypto.getRandomValues(new Uint8Array(16)),
                (b) => String.fromCharCode(b),
              ).join(""),
              dedupeByClientGeneratedToken: false,
              hostRecipientUrns: [recipientUrn],
            }),
          },
        );
        const body = await resp.text();
        return { status: resp.status, body: body.slice(0, 1500) };
      },
      { recipientUrn, text, csrf, originToken },
    ));

    if (apiResult.status >= 400) {
      return res.status(apiResult.status === 404 ? 404 : 502).json({
        error: `LinkedIn messaging API ${apiResult.status}: ${apiResult.body.slice(0, 300)}`,
        code: "API_ERROR",
      });
    }
    res.json({
      status: "ok",
      sent: true,
      profile_url: url,
      recipient: recipientUrn,
      api_status: apiResult.status,
    });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res
      .status(status)
      .json({ error: err.message, code: err.code || "SEND_ERROR" });
  }
}

// Newsletter nurture: send a connection invite with an optional ≤300-char
// note via POST voyagerRelationshipsDashMemberRelationships
// ?action=verifyQuotaAndCreateV2 — the endpoint LinkedIn's own frontend
// calls (same shape as the maintained linkedin-api libs). `dry_run: true`
// resolves the member but never POSTs.
async function handleConnect(req, res) {
  const { profile_url, vanity, note, dry_run, visit } = req.body || {};
  const slug = _vanityOf(profile_url, vanity);
  const url =
    profile_url || (slug ? `https://www.linkedin.com/in/${slug}/` : null);
  if (!url)
    return res
      .status(400)
      .json({ error: "profile_url or vanity is required" });
  if (note && note.length > 300)
    return res.status(400).json({ error: "note exceeds 300 characters" });
  try {
    await _linkedinPage();
    const csrf = await _csrfToken();
    if (!csrf) {
      return res
        .status(401)
        .json({ error: "No JSESSIONID — session expired", code: "NO_CSRF" });
    }
    if (visit !== false) {
      try {
        await navigate(url, 30000);
        await page.waitForTimeout(2000);
      } catch (_) {
        // Vanity slugs like /in/12345678/ sometimes abort the nav — the
        // identity API can still resolve them, so a failed visit is
        // non-fatal.
      }
    }

    const member = await _withCtxRetry(() => _resolveMember(slug, csrf));
    if (!member.urn) {
      return res.status(404).json({
        error: `Could not resolve profile ${slug} (identity API ${member.status})`,
        code: "NO_RECIPIENT",
      });
    }
    if (member.distance === "DISTANCE_1") {
      return res.json({
        status: "ok",
        already_connected: true,
        profile_url: url,
        recipient: member.urn,
      });
    }

    if (dry_run) {
      return res.json({
        status: "ok",
        dry_run: true,
        invited: false,
        profile_url: url,
        recipient: member.urn,
        distance: member.distance,
        note_filled: Boolean(note),
      });
    }

    const apiResult = await _withCtxRetry(() => page.evaluate(
      async ({ urn, note, headers }) => {
        const resp = await fetch(
          "https://www.linkedin.com/voyager/api/voyagerRelationshipsDashMemberRelationships?action=verifyQuotaAndCreateV2&decorationId=com.linkedin.voyager.dash.deco.relationships.InvitationCreationResultWithInvitee-2",
          {
            method: "POST",
            headers: { ...headers, "content-type": "application/json" },
            credentials: "include",
            body: JSON.stringify({
              invitee: { inviteeUnion: { memberProfile: urn } },
              customMessage: note || "",
            }),
          },
        );
        const body = await resp.text();
        return {
          status: resp.status,
          body: body.slice(0, 800),
          cantResend: body.includes("CANT_RESEND_YET"),
        };
      },
      { urn: member.urn, note: note || "", headers: VOYAGER_HEADERS(csrf) },
    ));

    if (apiResult.cantResend) {
      return res.status(409).json({
        error: "Invitation already pending (CANT_RESEND_YET)",
        code: "PENDING",
      });
    }
    if (apiResult.status >= 400) {
      return res.status(apiResult.status === 429 ? 429 : 502).json({
        error: `LinkedIn invite API ${apiResult.status}: ${apiResult.body.slice(0, 300)}`,
        code: apiResult.status === 429 ? "RATE_LIMITED" : "API_ERROR",
      });
    }
    res.json({
      status: "ok",
      invited: true,
      note: Boolean(note),
      profile_url: url,
      recipient: member.urn,
      api_status: apiResult.status,
    });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res
      .status(status)
      .json({ error: err.message, code: err.code || "CONNECT_ERROR" });
  }
}

async function handleSendMessage(req, res) {
  const { thread_id } = req.params;
  const { text } = req.body;
  if (!thread_id)
    return res.status(400).json({ error: "thread_id is required" });
  if (!text) return res.status(400).json({ error: "text is required" });
  try {
    await ensureBrowser();
    const url = `https://www.linkedin.com/messaging/thread/${thread_id}/`;
    await navigate(url, 30000);
    await page.waitForTimeout(3000);

    const editor = page
      .locator(
        'div[contenteditable="true"][role="textbox"], textarea[class*="msg-form"], [data-control-name="message_text"]',
      )
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not find the message input box" });
    }
    await editor.click();
    await page.keyboard.type(text);
    await page.waitForTimeout(500);

    const sendBtn = page
      .locator(
        'button[type="submit"], button:has-text("Send"), button[aria-label*="Send"]',
      )
      .first();
    if ((await sendBtn.count()) === 0) {
      await page.keyboard.press("Enter");
    } else {
      await sendBtn.click();
    }
    await page.waitForTimeout(2000);

    res.json({ status: "ok", sent: true, thread_id, text });
  } catch (err) {
    const status =
      err.code === "RATE_LIMITED" || err.status === 429 ? 429 : 500;
    res
      .status(status)
      .json({ error: err.message, code: err.code || "SEND_ERROR" });
  }
}

// Graceful shutdown
process.on("SIGTERM", async () => {
  await closeBrowser();
  process.exit(0);
});

app.listen(PORT, () => {
  console.log(`LinkedIn browser sidecar listening on port ${PORT}`);
});
