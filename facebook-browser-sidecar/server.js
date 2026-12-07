/**
 * Facebook Browser Automation Sidecar
 *
 * REST API that drives a persistent Playwright browser session for Facebook.
 * Covers personal-profile operations that the official Graph API does NOT
 * support (personal posting was removed from the Graph API years ago):
 *
 * Personal profile endpoints:
 *   GET  /health
 *   POST /session              — set storage state (cookies + localStorage)
 *   GET  /session              — check if session is alive
 *   GET  /profile              — read personal profile (name, bio, avatar, cover)
 *   POST /profile/bio          — update bio / intro text
 *   POST /profile/picture      — upload profile picture
 *   POST /profile/cover        — upload cover photo
 *   POST /profile/website      — update website in contact info
 *   POST /profile/work         — add work experience
 *   POST /profile/education    — add education
 *   POST /profile/location     — update current city / hometown
 *   POST /profile/quotes       — update favorite quotes
 *   POST /profile/contact      — update email / phone
 *   GET  /profile/cookies      — export current session cookies
 *
 * Personal posting endpoints (the main gap the Graph API leaves):
 *   POST /post/text            — post a text status update
 *   POST /post/photo           — post a photo (single or multi) with caption
 *   POST /post/link            — post a link with optional message
 *   POST /post/video           — upload a video with caption
 *
 * Page mode (optional — switch to a managed Page for posting):
 *   GET  /pages                — list Pages the user manages
 *   POST /page/:page_id/use    — switch the active session to a Page
 *   POST /page/post/text       — post text as the current Page
 *   POST /page/post/photo      — post a photo as the current Page
 *
 * Debug endpoints:
 *   GET  /screenshot           — capture current page as PNG
 *   GET  /debug/page-text      — get page body text
 *   GET  /debug/inspect?text=X — find HTML structure around a text label
 *   GET  /debug/inputs         — list all textareas/inputs on the page
 *   GET  /debug/html?text=X    — get raw HTML around a text match
 *   GET  /debug/buttons        — list all visible buttons/links with text
 *   GET  /debug/screenshot     — full-page screenshot as PNG
 *   POST /debug/navigate       — navigate to a URL (for debugging)
 *   GET  /debug/all-cookies    — export ALL context cookies (httpOnly, cross-domain)
 *                                ?domain=instagram.com to filter by domain
 *
 * Session is injected via POST /session with a Playwright storage_state
 * JSON (cookies + origins) or a cookies dict. Sessions are persisted to
 * /data/fb-session.json and restored on container restart.
 */

import express from "express";
import rateLimit from "express-rate-limit";
import { chromium } from "patchright";
import fs from "fs";
import path from "path";

const PORT = process.env.FACEBOOK_SIDECAR_PORT || 9226;

// ── Browser lifecycle ─────────────────────────────────────────────────────

let browser = null;
let context = null;
let page = null;
let storageState = null;
let activePageId = null; // set when switched to a Page profile
let lastNavAttempt = null; // last main-frame navigation request URL

async function ensureBrowser() {
  if (browser && browser.isConnected()) return;

  // Try to load a saved session if we don't have one in memory
  if (!storageState) {
    await loadSavedSession();
  }

  browser = await chromium.launch({
    headless: true,
    args: [
      "--disable-blink-features=AutomationControlled",
      "--disable-features=IsolateOrigins,site-per-process",
      "--disable-site-isolation-trials",
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--disable-gpu",
      "--disable-infobars",
      "--window-size=1920,1080",
    ],
  });

  const ctxOptions = {
    viewport: { width: 1920, height: 1080 },
    userAgent:
      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    locale: "en-US",
    timezoneId: "Europe/Athens",
    extraHTTPHeaders: { "Accept-Language": "en-US,en;q=0.9" },
    permissions: ["notifications"],
  };

  if (storageState) {
    // Playwright validates each origin by navigating to it; non-facebook
    // origins (e.g. fbsbx.com) abort and reject newContext. Login state only
    // lives on facebook.com — strip everything else at the choke point so
    // POST /session payloads AND the persisted session file are both safe.
    const safeOrigins = (storageState.origins || []).filter((o) => {
      try {
        return /(^|\.)facebook\.com$/.test(new URL(o.origin).hostname);
      } catch (_) {
        return false;
      }
    });
    ctxOptions.storageState = { ...storageState, origins: safeOrigins };
  }

  context = await browser.newContext(ctxOptions);
  await context.addInitScript(
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})",
  );
  // OAuth/onboarding flows open popups (e.g. the IG-business-login window
  // behind facebook.com/dialog/oauth "Get started"). They live in the same
  // context but are invisible to the single `page` handle — track them via
  // /debug/pages + /debug/activate so debug flows can drive the popup.
  context.on("page", (p) => {
    p.on("close", () => {
      const i = context.pages().indexOf(p);
      if (i >= 0 && p === page) page = context.pages()[0] || page;
    });
  });
  page = await context.newPage();
  // Record main-frame navigation ATTEMPTS: a redirect to an unreachable
  // URL (e.g. the http://localhost:8083 OAuth callback, which the sidecar
  // container cannot reach) fails before commit, so page.url() reports
  // chrome-error://chromewebdata/ and the real target URL is only visible
  // as the request URL. /debug/navigation-attempt exposes it.
  page.on("request", (req) => {
    try {
      if (req.isNavigationRequest() && req.frame() === page.mainFrame()) {
        lastNavAttempt = req.url();
      }
    } catch (_) {}
  });
}

async function closeBrowser() {
  if (browser) {
    await browser.close().catch(() => {});
    browser = null;
    context = null;
    page = null;
  }
}

/** Best-effort wait for page to settle (Facebook has long-polling). */
async function settle(timeout = 20000) {
  try {
    await page.waitForLoadState("networkidle", { timeout });
  } catch (_) {}
  await page.waitForTimeout(1500);
}

/** Click a locator even when transparent overlay divs intercept pointer
 * events at its centre (the recurring profile-picker wedge: Playwright's
 * actionability check times out on "subtree intercepts pointer events").
 * Marks the target, strips the elementFromPoint stack down to it, then
 * issues a real mouse click at the centre coordinates. */
async function clickThroughOverlay(locator) {
  const box = await locator.boundingBox({ timeout: 5000 }).catch(() => null);
  if (!box) return false;
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  await locator
    .evaluate((el) => el.setAttribute("data-fb-click-target", "1"))
    .catch(() => {});
  const cleared = await page
    .evaluate(
      ([x, y]) => {
        for (let i = 0; i < 10; i += 1) {
          const top = document.elementFromPoint(x, y);
          if (!top) break;
          if (top.closest("[data-fb-click-target]")) return true;
          top.style.pointerEvents = "none";
          top.setAttribute("data-fb-overlay-kill", "1");
        }
        return false;
      },
      [cx, cy],
    )
    .catch(() => false);
  if (!cleared) return false;
  await page.mouse.click(cx, cy);
  return true;
}

/** Dismiss any overlay dialogs left open (notifications panel, previous
 * composer, popups). They intercept pointer events on the composer trigger
 * and make Playwright clicks land on the wrong element. Escape is a real
 * key press — synthetic DOM events don't reach FB's React handlers. */
async function dismissOpenDialogs() {
  for (let i = 0; i < 4; i += 1) {
    const openDialogs = await page
      .locator('div[role="dialog"]:visible')
      .count()
      .catch(() => 0);
    if (openDialogs === 0) break;
    await page.keyboard.press("Escape").catch(() => {});
    await page.waitForTimeout(400);
    // Panels like Notifications ignore Escape — click a neutral corner.
    await page.mouse.click(8, 8).catch(() => {});
    await page.waitForTimeout(800);
  }
}

/** Wait for the feed composer trigger — it mounts lazily after networkidle
 * on some feed renders, so a bare count() right after settle() races and
 * intermittently 404s. Non-fatal: callers still run their fallbacks. */
async function waitForComposerTrigger(timeout = 15000) {
  try {
    await page.waitForSelector(
      '[role="button"]:has-text("What\'s on your mind"), ' +
        '[role="button"][aria-label*="on your mind"], ' +
        '[aria-label*="Create a post"]',
      { timeout, state: "visible" },
    );
    return true;
  } catch (_) {
    return false;
  }
}

const MAX_TEMP_FILE_BYTES = 50 * 1024 * 1024; // match express.json 50mb limit
const TEMP_ROOT = path.join(
  path.dirname(process.env.SESSION_FILE || "/data/fb-session.json"),
  "tmp",
);

/** Save a Buffer to a private temp file under /data (mkdtemp + mode 0o600). */
function bufferToTempFile(buffer, filename) {
  if (!Buffer.isBuffer(buffer)) {
    throw new Error("Expected a Buffer");
  }
  if (buffer.length > MAX_TEMP_FILE_BYTES) {
    throw new Error("Upload exceeds maximum allowed size");
  }
  let ext = path.extname(filename || "") || ".jpg";
  // Allow only a short alphanumeric extension (no path segments).
  if (!/^\.[A-Za-z0-9]{1,8}$/.test(ext)) {
    ext = ".bin";
  }
  fs.mkdirSync(TEMP_ROOT, { recursive: true, mode: 0o700 });
  const dir = fs.mkdtempSync(path.join(TEMP_ROOT, "fb-sidecar-"));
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
    if (path.basename(dir).startsWith("fb-sidecar-")) {
      fs.rmdirSync(dir);
    }
  } catch (_) {}
}

/** True only for facebook.com or a subdomain (not evilfacebook.com). */
function isFacebookCookieDomain(domain) {
  if (!domain) return false;
  const d = String(domain).replace(/^\./, "").toLowerCase();
  return d === "facebook.com" || d.endsWith(".facebook.com");
}

/** True only when the page URL host is facebook.com or a subdomain. */
function isFacebookPageUrl(urlStr) {
  try {
    const host = new URL(urlStr).hostname.toLowerCase();
    return host === "facebook.com" || host.endsWith(".facebook.com");
  } catch (_) {
    return false;
  }
}

/**
 * Check if we're logged in to Facebook.
 *
 * A URL-only check is insufficient — Facebook's profile picker page
 * ("Continue as X / Use another profile") appears at facebook.com/?crypted_string=...
 * and passes the URL check even though the session is NOT usable.
 *
 * This function checks three signals:
 *  1. URL is facebook.com and not /login, /checkpoint, /recover
 *  2. The `c_user` cookie exists (the real auth cookie — without it, no
 *     authenticated request will succeed)
 *  3. The page does NOT show the profile picker ("Continue as" / "Use another
 *     profile" / `crypted_string` query param)
 *
 * Returns true only when all three signals indicate a usable session.
 */
async function isLoggedIn() {
  return _isLoggedIn(true);
}

// allowPickerDismiss: first check may auto-dismiss the profile picker once,
// then re-evaluate. Prevents recursion and repeated clicks.
async function _isLoggedIn(allowPickerDismiss) {
  const url = page.url();
  if (!isFacebookPageUrl(url)) return false;
  if (
    url.includes("/login") ||
    url.includes("/checkpoint") ||
    url.includes("/recover")
  )
    return false;

  // The profile picker page has a crypted_string query param and shows
  // "Continue as <name>" / "Use another profile" — not a usable session.
  // Dismiss it once instead of reporting logged-out (publishes were failing
  // "Not logged in" purely because nobody clicked Continue).
  if (url.includes("crypted_string=")) {
    if (allowPickerDismiss && (await handleProfilePicker())) {
      return _isLoggedIn(false);
    }
    return false;
  }

  // Picker check BEFORE the cookie gate — when the session is fully
  // downgraded there's no c_user, and short-circuiting here meant the
  // picker never got dismissed (observed: publishes always "Not logged in").
  try {
    const bodyText = await page.innerText("body").catch(() => "");
    if (
      bodyText &&
      (bodyText.includes("Continue as ") ||
        bodyText.includes("Use another profile"))
    ) {
      if (allowPickerDismiss && (await handleProfilePicker())) {
        return _isLoggedIn(false);
      }
      return false;
    }
  } catch (_) {}

  // Check for the c_user cookie — the primary authentication cookie.
  // Without it, no authenticated Graph/web request will work.
  let hasCUser = false;
  try {
    if (context) {
      const cookies = await context.cookies();
      hasCUser = cookies.some(
        (c) => c.name === "c_user" && isFacebookCookieDomain(c.domain),
      );
    }
  } catch (_) {}
  if (!hasCUser) return false;

  // Last content check: an explicit logged-out wall.
  try {
    const bodyText = await page.innerText("body").catch(() => "");
    if (bodyText && bodyText.includes("Log in to Facebook")) {
      return false;
    }
  } catch (_) {}

  return true;
}

/** Find and click a Save button in a dialog or page. */
async function clickSave() {
  for (const sel of [
    'div[role="dialog"] button:has-text("Save")',
    'button[type="submit"]:has-text("Save")',
    'button:has-text("Save")',
    'div[role="dialog"] [role="button"]:has-text("Save")',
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

/** Dismiss any modal dialog by pressing Escape. */
async function closeDialogs() {
  for (let i = 0; i < 3; i++) {
    await page.keyboard.press("Escape");
    await page.waitForTimeout(500);
  }
}

// ── Robust selector framework ──────────────────────────────────────────────

/**
 * Try multiple selector strategies in order and return the first visible element.
 * Each strategy is a Playwright selector string. This makes the sidecar
 * resilient to Facebook layout changes.
 *
 * @param {string[]} selectors - Ordered list of CSS/Playwright selectors to try
 * @param {object} opts - { timeout: ms per selector, visible: require visibility }
 * @returns {Promise<Locator|null>} - The first matching visible locator, or null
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
 * Includes retry logic — tries each selector, then waits and retries up to
 * `retries` times.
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
 * Tries multiple strategies: aria-label, placeholder, dialog-scoped, any visible.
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
 * Handle Facebook profile picker ("Continue as X" / "Use another profile").
 * Returns true if picker was found and dismissed, false otherwise.
 */
let passkeyGateUntil = 0;  // 2026-12-07: passkey-wall cooldown - see handleProfilePicker
async function handleProfilePicker() {
  try {
    // Picker detection: the crypted_string= URL variant AND the plain
    // single-profile variant ("<Name>" heading + "Continue" + "Use another
    // profile") — the latter has a bare facebook.com/ URL, so a URL check
    // alone misses it (observed 2026-10-22: validate showed picker, handler
    // returned early, publishes kept failing "Not logged in").
    const url = page.url();
    const pickerMarker = await page
      .locator('text=/Use another profile/i')
      .first()
      .isVisible({ timeout: 2000 })
      .catch(() => false);
    if (!url.includes("crypted_string=") && !pickerMarker) return false;

    if (Date.now() < passkeyGateUntil) {
      return false; // passkey wall confirmed recently - suppress picker retries instead of click-looping
    }
    console.log("Profile picker detected — attempting to select profile");

    // Strategy 1: Click "Continue as [name]" button for the main profile
    // The profile picker shows cards with "Continue as <Name>" buttons
    let continueBtn = await findElement([
      '[role="button"]:has-text("Continue as "):visible',
      'button:has-text("Continue as "):visible',
      'a[role="button"]:has-text("Continue as "):visible',
    ], { timeout: 3000 });

    // Strategy 1b: single-profile variant shows a "Continue" button whose
    // accessible name is "Continue <Name>" via aria-label — an exact-name
    // match on "Continue" misses it. Match a Continue-prefixed accessible
    // name, then fall back to exact inner text.
    if (!continueBtn) {
      const byName = page.getByRole("button", { name: /^Continue\b/ }).first();
      if (await byName.isVisible({ timeout: 3000 }).catch(() => false)) {
        continueBtn = byName;
      }
    }
    if (!continueBtn) {
      const byText = page
        .locator('div[role="button"]')
        .filter({ hasText: /^Continue$/ })
        .first();
      if (await byText.isVisible({ timeout: 2000 }).catch(() => false)) {
        continueBtn = byText;
      }
    }

    if (continueBtn) {
      const clicked = await clickThroughOverlay(continueBtn).catch(() => false);
      if (!clicked) await continueBtn.click({ timeout: 10000 }).catch(() => {});
      await settle(10000);
      console.log("Clicked Continue as button");
      const postClickText = await page.innerText("body").catch(() => "");
      if (postClickText.includes("passkey") || postClickText.includes("Windows Hello") || postClickText.includes("fingerprint") || postClickText.includes("Try another way")) {
        passkeyGateUntil = Date.now() + 30 * 60 * 1000;
        console.log("Passkey wall detected after Continue - suppressing picker retries 30min (human gate, owner activated passkeys 2026-12-06)");
        return false;
      }
      // Persist updated session cookies after picker dismissal
      await saveSession();
      return true;
    }

    // Strategy 2: If "Use another profile" is shown, we might need to click it
    // and then select from a list (this is more complex)
    const useAnotherBtn = await findElement([
      '[role="button"]:has-text("Use another profile"):visible',
      'button:has-text("Use another profile"):visible',
    ], { timeout: 3000 });

    if (useAnotherBtn) {
      console.log("Use another profile shown — cannot auto-select without profile name");
      // Could implement profile selection logic here if needed
      return false;
    }

    // Strategy 3: Look for profile cards and click the first one that's not "Use another profile"
    const profileCards = await page.locator('[role="radio"], [data-testid*="profile"]').all();
    for (const card of profileCards) {
      const text = await card.innerText().catch(() => "");
      if (text && !text.includes("Use another profile") && !text.includes("Log in to Facebook")) {
        await card.click().catch(() => {});
        await page.waitForTimeout(1000);
        const submitBtn = await findElement([
          '[role="button"]:has-text("Continue"):visible',
          'button:has-text("Continue"):visible',
        ], { timeout: 3000 });
        if (submitBtn) {
          const clicked = await clickThroughOverlay(submitBtn).catch(() => false);
          if (!clicked) await submitBtn.click().catch(() => {});
          await settle(10000);
          console.log("Selected profile from picker");
          // Persist updated session cookies after picker dismissal
          await saveSession();
          return true;
        }
      }
    }
  } catch (e) {
    console.log(`handleProfilePicker error: ${e.message}`);
  }
  return false;
}

/**
 * Navigate to a URL, settle, dismiss dialogs, handle profile picker, and verify login.
 * Returns true if logged in, false otherwise.
 */
async function navigateAndCheck(url) {
  await ensureBrowser();
  for (let attempt = 0; attempt < 2; attempt++) {
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
    await settle();
    await closeDialogs();
    // Picker dismissal lands on the home feed, not the requested URL —
    // re-navigate so callers land on the section they asked for.
    if (!(await handleProfilePicker())) break;
  }
  return await isLoggedIn();
}

/**
 * Extract text from the page body, split into trimmed lines.
 * Useful for finding elements by text context when selectors fail.
 */
async function getPageLines() {
  const text = await page.innerText("body").catch(() => "");
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l);
}

/**
 * Find a clickable element near a text label by scanning the DOM tree.
 * Returns the locator or null.
 */
async function findButtonNearText(text, maxLevels = 5) {
  return page.evaluate(
    ({ text, maxLevels }) => {
      const walker = document.createTreeWalker(
        document.body,
        NodeFilter.SHOW_TEXT,
      );
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (node.textContent && node.textContent.trim() === text) {
          let el = node.parentElement;
          for (let i = 0; i < maxLevels && el; i++) {
            const btn = el.querySelector('[role="button"], button, a[href]');
            if (btn && btn.offsetParent !== null) {
              // Return a CSS path to this element
              return (
                el.getAttribute("data-testid") ||
                `[role="button"]:has-text("${text}")`
              );
            }
            el = el.parentElement;
          }
        }
      }
      return null;
    },
    { text, maxLevels },
  );
}

// ── Session persistence ────────────────────────────────────────────────────

const SESSION_FILE = process.env.SESSION_FILE || "/data/fb-session.json";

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

async function loadSavedSession() {
  try {
    if (!fs.existsSync(SESSION_FILE)) return false;
    const data = JSON.parse(fs.readFileSync(SESSION_FILE, "utf-8"));
    if (data.storageState) {
      storageState = data.storageState;
      return true;
    }
  } catch (_) {}
  return false;
}

// Periodic session persistence: saveSession() otherwise only fires on
// explicit login/check flows, so a long-lived session never refreshes the
// on-disk state — after a container recreate the sidecar restores a stale
// login and every Meta flow falls back to credential+2FA re-auth.
setInterval(() => {
  if (context) saveSession().catch(() => {});
}, 15 * 60 * 1000).unref();

async function exportCookies() {
  if (!context) return {};
  const cookies = await context.cookies();
  const result = {};
  for (const c of cookies) {
    if (isFacebookCookieDomain(c.domain)) {
      result[c.name] = c.value;
    }
  }
  return result;
}

// ── API: Session ───────────────────────────────────────────────────────────

async function handleSetSession(req, res) {
  const { storage_state, cookies } = req.body;
  if (!storage_state && !cookies) {
    return res
      .status(400)
      .json({ error: "storage_state or cookies is required" });
  }
  // If cookies dict is provided, build a storage_state from it
  if (cookies && !storage_state) {
    const cookieList = Object.entries(cookies).map(([name, value]) => ({
      name,
      value,
      domain: ".facebook.com",
      path: "/",
    }));
    storageState = { cookies: cookieList, origins: [] };
  } else {
    storageState = storage_state;
  }
  activePageId = null;
  await closeBrowser();
  try {
    await ensureBrowser();
  } catch (err) {
    return res.status(500).json({ error: `browser init failed: ${err.message}` });
  }
  try {
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    const loggedIn = await isLoggedIn();
    if (loggedIn) await saveSession();
    res.json({ status: "ok", logged_in: loggedIn, url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handleCheckSession(req, res) {
  try {
    await ensureBrowser();
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    const loggedIn = await isLoggedIn();
    res.json({
      status: "ok",
      logged_in: loggedIn,
      url: page.url(),
      active_page_id: activePageId,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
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
    await ensureBrowser();
    // Resume lane: when a verification_code is supplied and the page is
    // already sitting on a Meta auth surface (2FA/checkpoint), do NOT
    // re-navigate — goto() wipes the pending challenge server-side and
    // the retry can never reach the code input (observed 2026-11-22:
    // every coded retry timed out waiting for input[name=pass]).
    const onAuthSurface = async () => {
      const u = page.url();
      if (/two_factor|two_step_verification|checkpoint|\/approvals/.test(u))
        return true;
      return (
        (await page
          .locator('input#approvals_code, input[name="approvals_code"]')
          .count()
          .catch(() => 0)) > 0
      );
    };
    const resume2fa = !!verification_code && (await onAuthSurface());
    if (!resume2fa) {
      await page.goto("https://www.facebook.com/login", {
        waitUntil: "domcontentloaded",
        timeout: 60000,
      });
      await page.waitForTimeout(3000);
    }

    // Meta A/B serves three login surfaces on /login:
    //  a) classic form — input[name=email] + input[name=pass]
    //  b) profile picker — "<Name> Continue / Use another profile"
    //  c) Meta-Account page — profile pre-selected, password-only
    // Detect and drive each; a bare waitForSelector(email) times out on b/c.
    const hasEmail = async () => {
      const loc = page.locator('input[name="email"]').first();
      return (await loc.count()) > 0 && (await loc.isVisible().catch(() => false));
    };
    if (!resume2fa && !(await hasEmail())) {
      // (b) picker: real-mouse click on the profile card's Continue —
      // el.click() does not reach Meta's React handler reliably.
      const cont = page
        .locator('[role="main"] [role="button"]')
        .filter({ hasText: /^Continue$/ })
        .first();
      if ((await cont.count()) > 0) {
        await cont.click({ timeout: 8000 }).catch(() => {});
        await page.waitForTimeout(3000);
      }
    }
    if (resume2fa) {
      // already on the auth surface — skip credential submit entirely
    } else if (await hasEmail()) {
      await page.fill('input[name="email"]', username);
      await page.fill('input[name="pass"]', password);
      await page.press('input[name="pass"]', "Enter");
    } else {
      // (c) password-only variant — profile already chosen.
      // Meta Account Bloks modal inputs carry NO name attr (verified
      // 2026-12-04: input[name=pass] waitFor times out and the login
      // dies silently) — fall back to input[type=password].
      const pass = page
        .locator('input[name="pass"], input[type="password"]')
        .first();
      await pass.waitFor({ state: "visible", timeout: 30000 });
      await pass.click({ timeout: 5000 }).catch(() => {});
      await pass.fill(password);
      await pass.press("Enter");
    }

    // Wait for navigation — Meta's post-submit redirect is client-side
    // and slow; a single 8s snapshot misreports two_factor as failure.
    let currentUrl = page.url();
    for (let i = 0; i < 10; i++) {
      await page.waitForTimeout(4000);
      currentUrl = page.url();
      if (
        currentUrl.includes("checkpoint") ||
        currentUrl.includes("two_factor") ||
        currentUrl.includes("two_step_verification") ||
        (await isLoggedIn())
      ) {
        break;
      }
    }

    // Check for 2FA / checkpoint
    if (
      currentUrl.includes("checkpoint") ||
      currentUrl.includes("two_factor") ||
      currentUrl.includes("two_step_verification")
    ) {
      if (verification_code) {
        const codeInput = page
          .locator(
            'input#approvals_code, input[name="approvals_code"], ' +
              'input[name*="code" i], input[inputmode="numeric"], ' +
              'input[autocomplete="one-time-code"]',
          )
          .first();
        if ((await codeInput.count()) > 0) {
          await codeInput.fill(verification_code);
          await codeInput.press("Enter");
          await page.waitForTimeout(5000);
          if (await isLoggedIn()) {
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
            "Facebook 2FA required. Provide verification_code and retry.",
        });
      }
      return;
    }

    // Check if login succeeded
    if (await isLoggedIn()) {
      storageState = await context.storageState();
      await saveSession();
      res.json({ status: "ok", logged_in: true, storage_state: storageState });
    } else {
      // Check for error message
      let errorMsg = "Facebook login failed";
      try {
        const errorEl = page
          .locator(
            "div[role='alert'], .login_error, [data-testid='royal_login_error']",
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

// ── API: Personal profile read ─────────────────────────────────────────────

async function handleReadProfile(req, res) {
  try {
    await ensureBrowser();

    // Navigate to the user's own profile — Facebook redirects /me to the correct profile URL
    await page.goto("https://www.facebook.com/me", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // If redirected to home, try profile.php with the user ID from the page
    let profileUrl = page.url();
    let onFacebookHome = false;
    try {
      const homeUrl = new URL(profileUrl);
      const homePath = homeUrl.pathname || "/";
      onFacebookHome =
        isFacebookPageUrl(profileUrl) && (homePath === "/" || homePath === "");
    } catch (_) {
      onFacebookHome = false;
    }
    if (onFacebookHome) {
      // Try extracting user ID from cookies or page source
      const userId = await page
        .evaluate(() => {
          // Try to get user ID from the page's data
          const el =
            document.querySelector("[data-userid]") ||
            document.querySelector('[id^="pagelet_timeline"]');
          if (el) return el.getAttribute("data-userid");
          // Try from the JSON data
          const scripts = document.querySelectorAll(
            'script[type="application/json"]',
          );
          for (const s of scripts) {
            const text = s.textContent || "";
            const match = text.match(/"user_id":"(\d+)"/);
            if (match) return match[1];
          }
          return null;
        })
        .catch(() => null);

      if (userId) {
        await page.goto(`https://www.facebook.com/${userId}`, {
          waitUntil: "domcontentloaded",
          timeout: 60000,
        });
        await settle();
        profileUrl = page.url();
      } else {
        // Last resort: try the profile link in the navigation
        const profileLink = page
          .locator(
            'a[aria-label*="Profile"], a[aria-label*="profile"], a[href*="/profile.php?id="]',
          )
          .first();
        if ((await profileLink.count()) > 0) {
          const href = await profileLink.getAttribute("href");
          if (href) {
            await page.goto(
              href.startsWith("http")
                ? href
                : `https://www.facebook.com${href}`,
              { waitUntil: "domcontentloaded", timeout: 60000 },
            );
            await settle();
            profileUrl = page.url();
          }
        }
      }
    }

    const result = {
      url: profileUrl,
      name: null,
      bio: null,
      profile_pic_url: null,
      cover_url: null,
      friends_count: null,
    };

    // Name — Facebook shows the user's name in the profile header
    // Avoid picking up "Notifications" or other nav bar h1 elements
    const nameEl = page
      .locator(
        '[data-pagelet="ProfileName"] h1, h1[data-test-id="profile-name"], section h1, [role="main"] h1',
      )
      .first();
    if ((await nameEl.count()) > 0) {
      result.name = (await nameEl.innerText()).trim();
    }
    if (!result.name || result.name === "Notifications") {
      // Fallback: get name from the page title (e.g. "Themistoklis Baltzakis | Facebook")
      const titleName = await page.title().catch(() => "");
      if (titleName && titleName.includes("|")) {
        result.name = titleName.split("|")[0].trim();
      } else if (
        titleName &&
        !titleName.includes("Facebook") &&
        !titleName.includes("Notifications")
      ) {
        result.name = titleName.trim();
      }
    }
    if (!result.name || result.name === "Notifications") {
      // Try the og:title meta tag
      const ogTitle = await page
        .evaluate(() => {
          const meta = document.querySelector('meta[property="og:title"]');
          return meta ? meta.getAttribute("content") : null;
        })
        .catch(() => null);
      if (ogTitle) result.name = ogTitle;
    }
    if (!result.name || result.name === "Notifications") {
      // Last resort: extract from page text — look for a name-like string after the notifications count
      const pageText = await page.innerText("body").catch(() => "");
      const lines = pageText
        .split("\n")
        .map((l) => l.trim())
        .filter((l) => l);
      // The name usually appears right after "Edit cover photo" on the profile page
      const editCoverIdx = lines.findIndex((l) =>
        l.toLowerCase().includes("edit cover photo"),
      );
      if (editCoverIdx >= 0 && editCoverIdx + 1 < lines.length) {
        const candidate = lines[editCoverIdx + 1];
        if (
          candidate &&
          !candidate.includes("notifications") &&
          !candidate.includes("Notifications") &&
          candidate.length > 2
        ) {
          result.name = candidate;
        }
      }
    }

    // Profile picture
    const profilePic = page
      .locator(
        'img[data-imgperflogname="profilePhoto"], img[alt*="Profile photo"], img[alt*="profile photo"], img[src*="profile_pic"]',
      )
      .first();
    if ((await profilePic.count()) > 0) {
      result.profile_pic_url = await profilePic.getAttribute("src");
    }

    // Cover photo
    const coverImg = page
      .locator(
        'img[data-imgperflogname="coverPhoto"], img[alt*="Cover"], img[alt*="cover"], img[src*="cover"]',
      )
      .first();
    if ((await coverImg.count()) > 0) {
      result.cover_url = await coverImg.getAttribute("src");
    }

    // Bio / intro — try the about page for reliability
    try {
      await page.goto(profileUrl + "?sk=about", {
        waitUntil: "domcontentloaded",
        timeout: 30000,
      });
      await settle();
      const bioEl = page
        .locator(
          '[data-pagelet="ProfileActions"] span, div[data-sigil*="intro"] span, span:has-text("Lives in"), div[class*="intro"] span',
        )
        .first();
      if ((await bioEl.count()) > 0) {
        result.bio = (await bioEl.innerText()).trim();
      }
    } catch (_) {}

    res.json({ status: "ok", profile: result });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal bio update ───────────────────────────────────────────────

async function handleUpdateBio(req, res) {
  const { bio } = req.body;
  if (bio === undefined || bio === null) {
    return res.status(400).json({ error: "bio is required" });
  }
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about",
    );
    if (!loggedIn) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Facebook renders the bio editor INLINE on the About → Intro tab:
    //   - empty bio  → a role=button with text "About you" inside the Bio section
    //   - set bio    → an icon-only role=button with aria-label="Edit"
    // Clicking opens an inline editor (textarea + Public/Cancel/Save controls),
    // not a dialog. The textarea lives next to the "Introduce yourself" prompt.
    //
    // Strategy 1: DOM-structural — find the Bio heading, click Edit/"About you"
    // Strategy 2: text buttons "Edit bio" / "Add bio" (older layout)

    const clicked = await page.evaluate(() => {
      const norm = (s) => (s || "").trim();
      const bioHead = [...document.querySelectorAll("h2, h3, span")].find(
        (h) => norm(h.textContent) === "Bio",
      );
      if (!bioHead) return null;
      let container = bioHead.parentElement;
      for (let i = 0; i < 8 && container; i++) {
        const btns = [...container.querySelectorAll('[role="button"]')];
        const edit = btns.find((b) => {
          if (b.offsetParent === null) return false;
          const label = norm(b.getAttribute("aria-label"));
          // exact matches only — "Edit audience for …" also starts with "Edit"
          return (
            label === "Edit" ||
            label === "Add" ||
            label === "Edit bio" ||
            label === "Add bio"
          );
        });
        if (edit) {
          edit.click();
          return "edit-button";
        }
        const empty = btns.find(
          (b) => b.offsetParent !== null && norm(b.innerText) === "About you",
        );
        if (empty) {
          empty.click();
          return "about-you";
        }
        container = container.parentElement;
      }
      return null;
    });

    if (!clicked) {
      // Strategy 2: text-based buttons
      const textClicked = await findAndClick(
        [
          '[role="button"]:has-text("Edit bio")',
          '[role="button"]:has-text("Add bio")',
          'a:has-text("Edit bio")',
          'a:has-text("Add bio")',
        ],
        { retries: 1, settleMs: 3000 },
      );

      if (!textClicked) {
        return res.status(404).json({
          error:
            "Could not find the bio edit button. Facebook layout may have changed — use /debug/screenshot to inspect.",
        });
      }
    }

    await page.waitForTimeout(3000);

    // The editor is inline — grab a visible textarea that is NOT inside a
    // role=dialog flyout (e.g. notifications), which can also hold textareas.
    const bioInput = await page.evaluateHandle(() => {
      const inDialog = (el) => {
        for (let p = el; p; p = p.parentElement) {
          if (p.getAttribute && p.getAttribute("role") === "dialog")
            return true;
        }
        return false;
      };
      const tas = [...document.querySelectorAll("textarea")].filter(
        (t) => t.offsetParent !== null,
      );
      return tas.find((t) => !inDialog(t)) || tas[tas.length - 1] || null;
    });
    const bioEl = bioInput.asElement();
    if (!bioEl) {
      return res.status(404).json({
        error:
          "Could not locate the inline bio textarea after opening the editor",
      });
    }

    await bioEl.click();
    await page.keyboard.press("Control+a");
    await page.keyboard.press("Delete");
    await page.keyboard.type(bio, { delay: 15 });
    await page.waitForTimeout(500);

    // Save is scoped to the inline editor: find the ancestor that also
    // contains a "Cancel" control, then click "Save" within that scope.
    const saved = await page.evaluate(() => {
      const norm = (s) => (s || "").trim();
      const inDialog = (el) => {
        for (let p = el; p; p = p.parentElement) {
          if (p.getAttribute && p.getAttribute("role") === "dialog")
            return true;
        }
        return false;
      };
      const tas = [...document.querySelectorAll("textarea")].filter(
        (t) => t.offsetParent !== null,
      );
      const ta = tas.find((t) => !inDialog(t)) || tas[tas.length - 1];
      if (!ta) return false;
      let p = ta.parentElement;
      for (let i = 0; i < 15 && p; i++) {
        const btns = [...p.querySelectorAll('[role="button"], button')];
        if (btns.some((b) => norm(b.innerText) === "Cancel")) {
          const save = btns.find((b) => norm(b.innerText) === "Save");
          if (save) {
            save.click();
            return true;
          }
          return false;
        }
        p = p.parentElement;
      }
      return false;
    });
    if (!saved) {
      await clickSave();
    }
    await settle();
    await saveSession();

    res.json({ status: "ok", updated: ["bio"] });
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
    await page.goto("https://www.facebook.com/profile.php", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click the "Update profile picture" / camera icon on the profile photo
    const picEdit = page
      .locator(
        '[aria-label="Update profile picture"], [aria-label="Change profile photo"], ' +
          '[aria-label*="profile photo"], [aria-label*="Profile photo"], ' +
          'a:has-text("Update profile picture"), [role="button"]:has-text("Update profile picture"), ' +
          '[role="button"]:has-text("Add Photo")',
      )
      .first();

    // Hover over the profile picture area to reveal the edit button
    if ((await picEdit.count()) === 0) {
      const picArea = page
        .locator('img[data-imgperflogname="profilePhoto"], img[alt*="Profile"]')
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

    // Click "Upload Photo" if a submenu appears
    const uploadOption = page
      .locator(
        '[role="button"]:has-text("Upload Photo"), [role="menuitem"]:has-text("Upload Photo"), span:has-text("Upload Photo")',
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

      // Handle crop/adjust step — click "Save" or "Done"
      for (const btnText of ["Save", "Done", "Apply", "Create"]) {
        const btn = page
          .locator(
            `div[role="dialog"] button:has-text("${btnText}"), button:has-text("${btnText}"), [role="button"]:has-text("${btnText}")`,
          )
          .first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
          break;
        }
      }

      // Final save if a second step exists
      await clickSave();
      res.json({ status: "ok", updated: ["profile_picture"] });
    } finally {
      cleanupTempFile(tmpPath);
    }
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
    await page.goto("https://www.facebook.com/profile.php", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click "Edit Cover Photo" / camera icon on the cover area
    const coverEdit = page
      .locator(
        '[aria-label="Edit Cover Photo"], [aria-label*="cover photo"], [aria-label*="Cover Photo"], ' +
          'a:has-text("Edit Cover Photo"), [role="button"]:has-text("Edit Cover Photo"), ' +
          '[role="button"]:has-text("Add Cover Photo")',
      )
      .first();

    // Hover over the cover area to reveal the edit button
    if ((await coverEdit.count()) === 0) {
      const coverArea = page
        .locator(
          'img[data-imgperflogname="coverPhoto"], [class*="cover"], img[alt*="Cover"]',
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

    // Click "Upload Photo" if a submenu appears
    const uploadOption = page
      .locator(
        '[role="button"]:has-text("Upload Photo"), [role="menuitem"]:has-text("Upload Photo"), span:has-text("Upload Photo")',
      )
      .first();
    if (await uploadOption.isVisible().catch(() => false)) {
      await uploadOption.click();
      await page.waitForTimeout(1000);
    }

    const buffer = Buffer.from(image_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "cover.jpg");

    try {
      const fileInput = page
        .locator('input[type="file"][accept*="image"]')
        .first();
      await fileInput.setInputFiles(tmpPath);
      await page.waitForTimeout(3000);

      // Handle repositioning step — click "Save" or "Done"
      for (const btnText of ["Save", "Done", "Apply"]) {
        const btn = page
          .locator(
            `div[role="dialog"] button:has-text("${btnText}"), button:has-text("${btnText}"), [role="button"]:has-text("${btnText}")`,
          )
          .first();
        if (await btn.isVisible().catch(() => false)) {
          await btn.click();
          await page.waitForTimeout(2000);
          break;
        }
      }

      res.json({ status: "ok", updated: ["cover"] });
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
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_contact",
    );
    if (!loggedIn) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click "Edit" or "Edit Details" in the contact info section
    const clicked = await findAndClick(
      [
        '[role="button"]:has-text("Edit Details")',
        '[role="button"]:has-text("Edit details")',
        'a:has-text("Edit Details")',
        '[role="button"]:has-text("Edit")',
        'a:has-text("Edit")',
        '[aria-label*="Edit"]',
      ],
      { retries: 2, settleMs: 3000 },
    );

    if (!clicked) {
      return res
        .status(404)
        .json({ error: 'Could not locate the contact info "Edit" button' });
    }

    // Find the website input using multiple strategies
    const websiteInput = await findElement(
      [
        'div[role="dialog"] input[aria-label*="Website"]:visible',
        'div[role="dialog"] input[aria-label*="website"]:visible',
        'div[role="dialog"] input[placeholder*="Website"]:visible',
        'div[role="dialog"] input[placeholder*="website"]:visible',
        'div[role="dialog"] input[placeholder*="http"]:visible',
        'div[role="dialog"] input[placeholder*="URL"]:visible',
      ],
      { timeout: 3000 },
    );

    if (!websiteInput) {
      // Fallback: scan all inputs in the dialog for website-like attributes
      const inputs = await page
        .locator('div[role="dialog"] input:visible')
        .all();
      let found = null;
      for (const inp of inputs) {
        const ph = await inp.getAttribute("placeholder").catch(() => "");
        const label = await inp.getAttribute("aria-label").catch(() => "");
        if (
          (ph && /web|url|http/i.test(ph)) ||
          (label && /web|url|http/i.test(label))
        ) {
          found = inp;
          break;
        }
      }
      if (!found) {
        return res.status(404).json({
          error: "Could not locate the website input in contact info",
        });
      }
      await found.click();
      await page.keyboard.press("Control+a");
      await page.keyboard.press("Delete");
      await page.keyboard.type(website);
    } else {
      await websiteInput.click();
      await page.keyboard.press("Control+a");
      await page.keyboard.press("Delete");
      await page.keyboard.type(website);
    }
    await page.waitForTimeout(500);

    await clickSave();
    await saveSession();
    res.json({ status: "ok", updated: ["website"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Update work experience ────────────────────────────────────────────

async function handleUpdateWork(req, res) {
  const { company, position, description, start_year, end_year } = req.body;
  if (!company) return res.status(400).json({ error: "company is required" });
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_work",
    );
    if (!loggedIn)
      return res.status(401).json({ error: "Not logged in to Facebook" });

    const clicked = await findAndClick(
      [
        '[role="button"]:has-text("Add a workplace")',
        '[role="button"]:has-text("Edit workplace")',
        '[role="button"]:has-text("Add workplace")',
        'a:has-text("Add a workplace")',
        '[role="button"]:has-text("Add work")',
      ],
      { retries: 2, settleMs: 3000 },
    );

    if (!clicked) {
      return res
        .status(404)
        .json({ error: 'Could not find the "Add workplace" button' });
    }

    // Company input
    const companyInput = await findTextInput({
      scope: "dialog",
      label: "Company",
    });
    if (companyInput) {
      await companyInput.click();
      await page.keyboard.type(company);
      await page.waitForTimeout(2000);
      // Click the first suggestion or press Enter
      await page.keyboard.press("ArrowDown");
      await page.keyboard.press("Enter");
      await page.waitForTimeout(1000);
    }

    // Position input
    if (position) {
      const positionInput = await findTextInput({
        scope: "dialog",
        label: "Position",
      });
      if (positionInput) {
        await positionInput.click();
        await page.keyboard.type(position);
        await page.waitForTimeout(500);
      }
    }

    await clickSave();
    await saveSession();
    res.json({ status: "ok", updated: ["work"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Update education ──────────────────────────────────────────────────

async function handleUpdateEducation(req, res) {
  const { school, degree, start_year, end_year } = req.body;
  if (!school) return res.status(400).json({ error: "school is required" });
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_education",
    );
    if (!loggedIn)
      return res.status(401).json({ error: "Not logged in to Facebook" });

    const clicked = await findAndClick(
      [
        '[role="button"]:has-text("Add a school")',
        '[role="button"]:has-text("Add school")',
        '[role="button"]:has-text("Edit school")',
        'a:has-text("Add a school")',
      ],
      { retries: 2, settleMs: 3000 },
    );

    if (!clicked) {
      return res
        .status(404)
        .json({ error: 'Could not find the "Add school" button' });
    }

    const schoolInput = await findTextInput({
      scope: "dialog",
      label: "School",
    });
    if (schoolInput) {
      await schoolInput.click();
      await page.keyboard.type(school);
      await page.waitForTimeout(2000);
      await page.keyboard.press("ArrowDown");
      await page.keyboard.press("Enter");
      await page.waitForTimeout(1000);
    }

    if (degree) {
      const degreeInput = await findTextInput({
        scope: "dialog",
        label: "Degree",
      });
      if (degreeInput) {
        await degreeInput.click();
        await page.keyboard.type(degree);
        await page.waitForTimeout(500);
      }
    }

    await clickSave();
    await saveSession();
    res.json({ status: "ok", updated: ["education"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Update location (current city / hometown) ─────────────────────────

async function handleUpdateLocation(req, res) {
  const { current_city, hometown } = req.body;
  if (!current_city && !hometown) {
    return res
      .status(400)
      .json({ error: "current_city or hometown is required" });
  }
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_places",
    );
    if (!loggedIn)
      return res.status(401).json({ error: "Not logged in to Facebook" });

    const updated = [];
    if (current_city) {
      const clicked = await findAndClick(
        [
          '[role="button"]:has-text("Add current city")',
          '[role="button"]:has-text("Edit current city")',
          'a:has-text("Add current city")',
        ],
        { retries: 1, settleMs: 3000 },
      );
      if (clicked) {
        const input = await findTextInput({
          scope: "dialog",
          label: "Current city",
        });
        if (input) {
          await input.click();
          await page.keyboard.type(current_city);
          await page.waitForTimeout(2000);
          await page.keyboard.press("ArrowDown");
          await page.keyboard.press("Enter");
          await page.waitForTimeout(1000);
          await clickSave();
          updated.push("current_city");
        }
      }
    }
    if (hometown) {
      const clicked = await findAndClick(
        [
          '[role="button"]:has-text("Add hometown")',
          '[role="button"]:has-text("Edit hometown")',
          'a:has-text("Add hometown")',
        ],
        { retries: 1, settleMs: 3000 },
      );
      if (clicked) {
        const input = await findTextInput({
          scope: "dialog",
          label: "Hometown",
        });
        if (input) {
          await input.click();
          await page.keyboard.type(hometown);
          await page.waitForTimeout(2000);
          await page.keyboard.press("ArrowDown");
          await page.keyboard.press("Enter");
          await page.waitForTimeout(1000);
          await clickSave();
          updated.push("hometown");
        }
      }
    }
    await saveSession();
    res.json({ status: "ok", updated });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Update quotes (favorite quotes section) ───────────────────────────

async function handleUpdateQuotes(req, res) {
  const { quotes } = req.body;
  if (!quotes) return res.status(400).json({ error: "quotes is required" });
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_details",
    );
    if (!loggedIn)
      return res.status(401).json({ error: "Not logged in to Facebook" });

    const clicked = await findAndClick(
      [
        '[role="button"]:has-text("Add quotes")',
        '[role="button"]:has-text("Edit quotes")',
        'a:has-text("Add quotes")',
      ],
      { retries: 2, settleMs: 3000 },
    );

    if (!clicked) {
      return res
        .status(404)
        .json({ error: "Could not find the quotes edit button" });
    }

    const input = await findTextInput({ scope: "dialog", label: "Quotes" });
    if (!input) {
      return res
        .status(404)
        .json({ error: "Could not locate the quotes textarea" });
    }
    await input.click();
    await page.keyboard.press("Control+a");
    await page.keyboard.press("Delete");
    await page.keyboard.type(quotes);
    await page.waitForTimeout(500);
    await clickSave();
    await saveSession();
    res.json({ status: "ok", updated: ["quotes"] });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Update contact info (email, phone) ────────────────────────────────

async function handleUpdateContact(req, res) {
  const { email, phone } = req.body;
  if (!email && !phone) {
    return res.status(400).json({ error: "email or phone is required" });
  }
  try {
    const loggedIn = await navigateAndCheck(
      "https://www.facebook.com/profile.php?sk=about_contact",
    );
    if (!loggedIn)
      return res.status(401).json({ error: "Not logged in to Facebook" });

    const clicked = await findAndClick(
      [
        '[role="button"]:has-text("Edit Details")',
        '[role="button"]:has-text("Edit details")',
        'a:has-text("Edit Details")',
        '[role="button"]:has-text("Edit")',
      ],
      { retries: 2, settleMs: 3000 },
    );

    if (!clicked) {
      return res
        .status(404)
        .json({ error: 'Could not find the contact info "Edit" button' });
    }

    const updated = [];
    if (email) {
      const emailInput = await findElement(
        [
          'div[role="dialog"] input[aria-label*="Email"]:visible',
          'div[role="dialog"] input[placeholder*="Email"]:visible',
          'div[role="dialog"] input[type="email"]:visible',
        ],
        { timeout: 2000 },
      );
      if (emailInput) {
        await emailInput.click();
        await page.keyboard.press("Control+a");
        await page.keyboard.press("Delete");
        await page.keyboard.type(email);
        updated.push("email");
      }
    }
    if (phone) {
      const phoneInput = await findElement(
        [
          'div[role="dialog"] input[aria-label*="Phone"]:visible',
          'div[role="dialog"] input[placeholder*="Phone"]:visible',
          'div[role="dialog"] input[type="tel"]:visible',
        ],
        { timeout: 2000 },
      );
      if (phoneInput) {
        await phoneInput.click();
        await page.keyboard.press("Control+a");
        await page.keyboard.press("Delete");
        await page.keyboard.type(phone);
        updated.push("phone");
      }
    }
    await clickSave();
    await saveSession();
    res.json({ status: "ok", updated });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Export cookies ────────────────────────────────────────────────────

async function handleExportCookies(req, res) {
  try {
    await ensureBrowser();
    const cookies = await exportCookies();
    const loggedIn = await isLoggedIn();
    res.json({ status: "ok", logged_in: loggedIn, cookies });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal posting — text status ────────────────────────────────────

async function handlePostText(req, res) {
  const { message, privacy } = req.body;
  if (!message) return res.status(400).json({ error: "message is required" });
  // privacy: 'public' | 'friends' | 'only_me' (default: friends)
  try {
    await ensureBrowser();
    const recent = await findRecentDuplicate(message);
    if (recent) return respondWithDuplicate(res, recent);
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissOpenDialogs();
    await waitForComposerTrigger();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click the "What's on your mind?" composer
    const composer = page
      .locator(
        '[role="button"]:has-text("What\'s on your mind"), ' +
          'div:has-text("What\'s on your mind"):not(:has(div:has-text("What\'s on your mind")))',
      )
      .first();
    // Fallback: the composer trigger is often a label/placeholder
    let composerTrigger = composer;
    if ((await composerTrigger.count()) === 0) {
      composerTrigger = page
        .locator(
          '[role="button"][aria-label*="on your mind"], [aria-label*="Create a post"]',
        )
        .first();
    }
    if ((await composerTrigger.count()) === 0) {
      // Fallback: click the text input area at the top of the feed
      composerTrigger = page.locator('div[role="textbox"]:visible').first();
    }
    if ((await composerTrigger.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the Facebook post composer" });
    }
    await composerTrigger.click();
    // Wait for the dialog's editor to mount — 2s fixed wait races slow opens
    try {
      await page.waitForSelector(
        'div[role="dialog"] div[role="textbox"], ' +
          'div[role="dialog"] div[contenteditable="true"]',
        { timeout: 15000, state: "visible" },
      );
    } catch (_) {}
    await page.waitForTimeout(500);

    // Set privacy if specified (before typing)
    if (privacy) {
      await setPrivacy(privacy);
    }

    // Type the message into the contenteditable composer. Scope to the open
    // dialog first — the feed composer behind the modal also matches the
    // generic textbox selector.
    const dialogEditor = page
      .locator(
        'div[role="dialog"] div[role="textbox"]:visible, ' +
          'div[role="dialog"] div[contenteditable="true"]:visible',
      )
      .first();
    const fallbackEditor = page
      .locator(
        'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
      )
      .first();
    const editor =
      (await dialogEditor.count()) > 0 ? dialogEditor : fallbackEditor;
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post text editor" });
    }
    // FB overlays intercept pointer events — focus via JS, skip click.
    await editor.evaluate((el) => el.focus());
    await page.waitForTimeout(500);
    await page.keyboard.type(message);
    await page.waitForTimeout(1000);

    // Click "Post"
    const attemptAt = Date.now();
    const posted = await clickPost();
    if (!posted) {
      return res
        .status(500)
        .json({ error: "Could not find the Post button after typing" });
    }

    await settle();
    // Confirm the post actually landed and surface its permalink — callers
    // (publishing.py) treat a missing post id/url as a failed publish.
    const verified = await verifyPosted(message, attemptAt);
    if (!verified) {
      return res
        .status(502)
        .json({ error: "Post click succeeded but the post was not found on the profile — unconfirmed" });
    }
    res.json({
      status: "ok",
      posted: true,
      url: verified.url,
      post_id: verified.postId,
      message: "Text status posted to personal profile",
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal posting — photo(s) with caption ──────────────────────────

async function handlePostPhoto(req, res) {
  const { message, images, privacy } = req.body;
  // images: array of { image_base64, filename } — 1 to 10 photos
  if (!images || !Array.isArray(images) || images.length === 0) {
    return res.status(400).json({
      error: "images must be a non-empty array of { image_base64, filename }",
    });
  }
  if (images.length > 10) {
    return res.status(400).json({ error: "Maximum 10 photos per post" });
  }
  try {
    await ensureBrowser();
    const recent = await findRecentDuplicate(message);
    if (recent) return respondWithDuplicate(res, recent);
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissOpenDialogs();
    await waitForComposerTrigger();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click "Photo/video" under the composer, or open the composer first
    const photoVideoBtn = page
      .locator(
        '[role="button"]:has-text("Photo/video"), [role="button"]:has-text("Photo/Video"), a:has-text("Photo/video")',
      )
      .first();
    if ((await photoVideoBtn.count()) > 0) {
      await photoVideoBtn.click();
      await page.waitForTimeout(2000);
    } else {
      // Open the composer first, then find the photo/video tab
      const composer = page
        .locator(
          '[role="button"]:has-text("What\'s on your mind"), [aria-label*="on your mind"]',
        )
        .first();
      if ((await composer.count()) > 0) {
        await composer.click();
        await page.waitForTimeout(2000);
        const tab = page
          .locator(
            '[role="button"]:has-text("Photo/video"), [role="button"]:has-text("Photo/Video")',
          )
          .first();
        if ((await tab.count()) > 0) {
          await tab.click();
          await page.waitForTimeout(1000);
        }
      }
    }

    // Set privacy if specified
    if (privacy) {
      await setPrivacy(privacy);
    }

    // Upload all images via the file input
    const fileInput = page
      .locator('input[type="file"][accept*="image"]')
      .first();
    if ((await fileInput.count()) === 0) {
      // Wait a bit more for the input to appear after clicking Photo/video
      await page.waitForTimeout(2000);
    }
    if ((await fileInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the photo file input" });
    }

    const tmpPaths = [];
    try {
      for (const img of images) {
        const buffer = Buffer.from(img.image_base64, "base64");
        const tmpPath = bufferToTempFile(
          buffer,
          img.filename || `photo-${Date.now()}.jpg`,
        );
        tmpPaths.push(tmpPath);
      }
      await fileInput.setInputFiles(tmpPaths);
      // Wait for the media preview to finish processing — FB shows a "..."
      // spinner in the media area and the Next button stays disabled until
      // the upload completes.
      for (let i = 0; i < 30; i++) {
        await page.waitForTimeout(1000);
        const ready = await page
          .evaluate(() => {
            const next = [
              ...document.querySelectorAll(
                'div[role="dialog"] button, div[role="dialog"] [role="button"]',
              ),
            ].find((e) => (e.innerText || "").trim() === "Next");
            const imgs = document.querySelectorAll('div[role="dialog"] img');
            const spinner = document.querySelector(
              'div[role="dialog"] [role="progressbar"], div[role="dialog"] svg[aria-label*="loading" i]',
            );
            return {
              nextEnabled: !!(
                next &&
                !next.disabled &&
                next.getAttribute("aria-disabled") !== "true"
              ),
              imgs: imgs.length,
              spinner: !!spinner,
            };
          })
          .catch(() => ({}));
        if (ready.nextEnabled || (ready.imgs > 0 && !ready.spinner)) break;
      }

      // Type caption if provided. Scope to the open dialog first — the feed
      // composer behind the modal also matches the generic textbox selector
      // and its clicks get intercepted by the dialog backdrop.
      if (message) {
        const editor = page
          .locator(
            'div[role="dialog"] div[role="textbox"]:visible, ' +
              'div[role="dialog"] div[contenteditable="true"]:visible',
          )
          .first();
        const fallback = page
          .locator(
            'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
          )
          .first();
        const target = (await editor.count()) > 0 ? editor : fallback;
        if ((await target.count()) > 0) {
          // FB overlays intercept pointer events on the composer — focus via
          // JS and type, skipping Playwright's actionability checks.
          await target.evaluate((el) => el.focus());
          await page.waitForTimeout(500);
          await page.keyboard.type(message);
          await page.waitForTimeout(1000);
        }
      }

      // FB's new composer is two-step: "Next" on the media step, then "Post"
      // on the confirm screen. Click Next first when present.
      const nextBtn = await page
        .evaluate(() => {
          const el = [
            ...document.querySelectorAll(
              'div[role="dialog"] button, div[role="dialog"] [role="button"]',
            ),
          ].find(
            (e) =>
              (e.innerText || "").trim() === "Next" && e.offsetParent !== null,
          );
          if (el) {
            el.click();
            return true;
          }
          return false;
        })
        .catch(() => false);
      if (nextBtn) await page.waitForTimeout(3000);

      // Click "Post"
      const attemptAt = Date.now();
      const posted = await clickPost();
      if (!posted) {
        return res.status(500).json({
          error: "Could not find the Post button after uploading photos",
        });
      }

      // Wait for upload + post to complete (photo uploads take longer)
      await settle(60000);
      const verified = await verifyPosted(message, attemptAt);
      if (!verified) {
        return res.status(502).json({
          error:
            "Post click succeeded but the post was not found on the profile — unconfirmed",
        });
      }
      res.json({
        status: "ok",
        posted: true,
        url: verified.url,
        post_id: verified.postId,
        photo_count: images.length,
        message: "Photo post submitted to personal profile",
      });
    } finally {
      for (const p of tmpPaths) {
        cleanupTempFile(p);
      }
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal posting — link with optional message ─────────────────────

async function handlePostLink(req, res) {
  const { url, message, privacy } = req.body;
  if (!url) return res.status(400).json({ error: "url is required" });
  try {
    await ensureBrowser();
    const recent = await findRecentDuplicate(message);
    if (recent) return respondWithDuplicate(res, recent);
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissOpenDialogs();
    await waitForComposerTrigger();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Open the composer
    const composer = page
      .locator(
        '[role="button"]:has-text("What\'s on your mind"), [aria-label*="on your mind"]',
      )
      .first();
    if ((await composer.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the Facebook post composer" });
    }
    await composer.click();
    await page.waitForTimeout(2000);

    // Set privacy if specified
    if (privacy) {
      await setPrivacy(privacy);
    }

    // Type the message + URL into the composer — Facebook auto-generates a link preview
    const editor = page
      .locator(
        'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
      )
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post text editor" });
    }
    await editor.click();
    await page.waitForTimeout(500);
    const text = message ? `${message}\n${url}` : url;
    await page.keyboard.type(text);
    await page.waitForTimeout(3000); // wait for link preview to generate

    // Click "Post"
    const attemptAt = Date.now();
    const posted = await clickPost();
    if (!posted) {
      return res.status(500).json({ error: "Could not find the Post button" });
    }

    await settle();
    const verified = await verifyPosted(message, attemptAt);
    if (!verified) {
      return res.status(502).json({
        error:
          "Post click succeeded but the post was not found on the profile — unconfirmed",
      });
    }
    res.json({
      status: "ok",
      posted: true,
      url: verified.url,
      post_id: verified.postId,
      shared_url: url,
      message: "Link post submitted to personal profile",
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Personal posting — video with caption ─────────────────────────────

async function handlePostVideo(req, res) {
  const { message, video_base64, filename, privacy } = req.body;
  if (!video_base64)
    return res.status(400).json({ error: "video_base64 is required" });
  try {
    await ensureBrowser();
    const recent = await findRecentDuplicate(message);
    if (recent) return respondWithDuplicate(res, recent);
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    await dismissOpenDialogs();
    await waitForComposerTrigger();

    // Click "Photo/video" to open the photo/video upload dialog
    const photoVideoBtn = page
      .locator(
        '[role="button"]:has-text("Photo/video"), [role="button"]:has-text("Photo/Video")',
      )
      .first();
    if ((await photoVideoBtn.count()) > 0) {
      await photoVideoBtn.click();
      await page.waitForTimeout(2000);
    }

    // Upload the video via the file input
    const fileInput = page.locator('input[type="file"]').first();
    if ((await fileInput.count()) === 0) {
      await page.waitForTimeout(2000);
    }
    if ((await fileInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the video file input" });
    }

    const buffer = Buffer.from(video_base64, "base64");
    const tmpPath = bufferToTempFile(buffer, filename || "video.mp4");

    try {
      await fileInput.setInputFiles(tmpPath);
      // Video uploads take significantly longer than photos
      await page.waitForTimeout(5000);

      // Type caption if provided — scope to the open dialog so the feed
      // composer behind the modal doesn't intercept the click.
      if (message) {
        const editor = page
          .locator(
            'div[role="dialog"] div[role="textbox"]:visible, ' +
              'div[role="dialog"] div[contenteditable="true"]:visible',
          )
          .first();
        const fallback = page
          .locator(
            'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
          )
          .first();
        const target = (await editor.count()) > 0 ? editor : fallback;
        if ((await target.count()) > 0) {
          await target.evaluate((el) => el.focus());
          await page.waitForTimeout(500);
          await page.keyboard.type(message);
          await page.waitForTimeout(1000);
        }
      }

      // Privacy must be set on the post-upload composer — the video dialog
      // mounts its own audience control after the file is attached, so
      // setting it earlier is silently discarded.
      if (privacy) {
        await setPrivacy(privacy);
      }

      // Click "Post"
      const attemptAt = Date.now();
      const posted = await clickPost();
      if (!posted) {
        return res.status(500).json({
          error: "Could not find the Post button after uploading video",
        });
      }

      // Video processing takes longer — wait up to 120s
      await settle(120000);
      const verified = await verifyPosted(message, attemptAt);
      if (!verified) {
        return res.status(502).json({
          error:
            "Post click succeeded but the post was not found on the profile — unconfirmed",
        });
      }
      res.json({
        status: "ok",
        posted: true,
        url: verified.url,
        post_id: verified.postId,
        message: "Video post submitted to personal profile",
      });
    } finally {
      try {
        cleanupTempFile(tmpPath);
      } catch (_) {}
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── API: Page management ────────────────────────────────────────────────────

async function handleListPages(req, res) {
  try {
    await ensureBrowser();
    // Use the Graph API-like page: /me/accounts is not available via browser,
    // so we navigate to the Pages management UI
    await page.goto("https://www.facebook.com/pages/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Extract page entries from the Pages management page
    const pages = await page
      .evaluate(() => {
        const results = [];
        // Facebook renders page cards with links to /<page-name> or /profile.php?id=<id>
        const links = document.querySelectorAll(
          'a[href*="/profile.php?id="], a[href^="/"][href*="-"]',
        );
        const seen = new Set();
        for (const link of links) {
          const href = link.getAttribute("href") || "";
          const text = (link.innerText || "").trim();
          if (
            text &&
            text.length > 1 &&
            !seen.has(href) &&
            !href.includes("/settings") &&
            !href.includes("/help")
          ) {
            seen.add(href);
            // Try to extract page ID from the href
            const idMatch = href.match(/id=(\d+)/);
            results.push({
              name: text.substring(0, 100),
              url: href.startsWith("http")
                ? href
                : `https://www.facebook.com${href}`,
              page_id: idMatch ? idMatch[1] : null,
            });
          }
        }
        return results.slice(0, 20);
      })
      .catch(() => []);

    res.json({ status: "ok", pages });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handleUsePage(req, res) {
  const { page_id } = req.params;
  try {
    await ensureBrowser();

    // Navigate to the page, then use Facebook's "Switch to Page" feature
    // The i_user cookie approach (from fbpost) is more reliable, but
    // switching via the UI works for most pages.
    await page.goto(`https://www.facebook.com/profile.php?id=${page_id}`, {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click "Switch to Page" or "Log in as Page"
    const switchBtn = page
      .locator(
        '[role="button"]:has-text("Switch"), [role="button"]:has-text("Switch to Page"), ' +
          'a:has-text("Switch to Page"), [aria-label*="Switch"]',
      )
      .first();
    if ((await switchBtn.count()) > 0) {
      await switchBtn.click();
      await page.waitForTimeout(3000);
      activePageId = page_id;
      res.json({
        status: "ok",
        active_page_id: page_id,
        message: "Switched to Page context",
      });
    } else {
      // Some pages allow posting directly without switching
      activePageId = page_id;
      res.json({
        status: "ok",
        active_page_id: page_id,
        message:
          "Page context set (no explicit switch button found — posting will target this page)",
      });
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handlePagePostText(req, res) {
  const { message } = req.body;
  if (!message) return res.status(400).json({ error: "message is required" });
  if (!activePageId)
    return res
      .status(400)
      .json({ error: "No active Page — call POST /page/:page_id/use first" });
  try {
    await ensureBrowser();
    // Navigate to the page's feed
    await page.goto(`https://www.facebook.com/profile.php?id=${activePageId}`, {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissOpenDialogs();
    await waitForComposerTrigger();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click the composer on the page
    const composer = page
      .locator(
        '[role="button"]:has-text("What\'s on your mind"), [aria-label*="on your mind"]',
      )
      .first();
    if ((await composer.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the Page post composer" });
    }
    await composer.click();
    await page.waitForTimeout(2000);

    const editor = page
      .locator(
        'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
      )
      .first();
    if ((await editor.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the post text editor" });
    }
    await editor.click();
    await page.waitForTimeout(500);
    await page.keyboard.type(message);
    await page.waitForTimeout(1000);

    const posted = await clickPost();
    if (!posted) {
      return res.status(500).json({ error: "Could not find the Post button" });
    }

    await settle();
    res.json({
      status: "ok",
      posted: true,
      page_id: activePageId,
      message: "Text posted to Page",
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

async function handlePagePostPhoto(req, res) {
  const { message, images } = req.body;
  if (!images || !Array.isArray(images) || images.length === 0) {
    return res.status(400).json({ error: "images must be a non-empty array" });
  }
  if (!activePageId)
    return res
      .status(400)
      .json({ error: "No active Page — call POST /page/:page_id/use first" });
  try {
    await ensureBrowser();
    await page.goto(`https://www.facebook.com/profile.php?id=${activePageId}`, {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    await dismissOpenDialogs();
    await waitForComposerTrigger();

    if (!(await isLoggedIn())) {
      return res.status(401).json({ error: "Not logged in to Facebook" });
    }

    // Click "Photo/video" on the page composer
    const photoVideoBtn = page
      .locator(
        '[role="button"]:has-text("Photo/video"), [role="button"]:has-text("Photo/Video")',
      )
      .first();
    if ((await photoVideoBtn.count()) > 0) {
      await photoVideoBtn.click();
      await page.waitForTimeout(2000);
    }

    const fileInput = page
      .locator('input[type="file"][accept*="image"]')
      .first();
    if ((await fileInput.count()) === 0) {
      await page.waitForTimeout(2000);
    }
    if ((await fileInput.count()) === 0) {
      return res
        .status(404)
        .json({ error: "Could not locate the photo file input" });
    }

    const tmpPaths = [];
    try {
      for (const img of images) {
        const buffer = Buffer.from(img.image_base64, "base64");
        const tmpPath = bufferToTempFile(
          buffer,
          img.filename || `page-photo-${Date.now()}.jpg`,
        );
        tmpPaths.push(tmpPath);
      }
      await fileInput.setInputFiles(tmpPaths);
      await page.waitForTimeout(3000);

      if (message) {
        const editor = page
          .locator(
            'div[role="textbox"]:visible, div[contenteditable="true"]:visible',
          )
          .first();
        if ((await editor.count()) > 0) {
          await editor.click();
          await page.waitForTimeout(500);
          await page.keyboard.type(message);
          await page.waitForTimeout(1000);
        }
      }

      const posted = await clickPost();
      if (!posted) {
        return res
          .status(500)
          .json({ error: "Could not find the Post button" });
      }

      await settle(60000);
      res.json({
        status: "ok",
        posted: true,
        page_id: activePageId,
        photo_count: images.length,
        message: "Photo posted to Page",
      });
    } finally {
      for (const p of tmpPaths) {
        cleanupTempFile(p);
      }
    }
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
}

// ── Helpers: privacy + post button ─────────────────────────────────────────

/** Set the privacy of the current composer: 'public' | 'friends' | 'only_me' */
async function setPrivacy(privacy) {
  try {
    const labelMap = {
      public: "Public",
      friends: "Friends",
      only_me: "Only me",
    };
    const targetLabel = labelMap[privacy] || privacy;

    // Scope to the composer dialog — a page-level "Friends" match could be
    // the feed's nav filter, not the audience chip.
    const composerDialog = page
      .locator(
        'div[role="dialog"]:has(div[role="textbox"]), ' +
          'div[role="dialog"]:has(div[contenteditable="true"])',
      )
      .first();
    const scope =
      (await composerDialog.count()) > 0 ? composerDialog : page.locator("body");
    const privacyBtn = scope
      .locator(
        '[role="button"][aria-label*="Friends"], [role="button"][aria-label*="Public"], ' +
          '[role="button"][aria-label*="Only me"], [role="button"][aria-label*="privacy" i], ' +
          '[role="button"]:has-text("Friends"), [role="button"]:has-text("Public")',
      )
      .first();
    if ((await privacyBtn.count()) === 0) return false;
    await privacyBtn.click();
    await page.waitForTimeout(1500);

    // The "Post audience" sheet opens on top. Pick the exact row via JS —
    // div:has-text() matches huge ancestor containers and the click lands
    // on the dialog shell instead of the option.
    const clicked = await page.evaluate((label) => {
      const dialogs = [...document.querySelectorAll('div[role="dialog"]')].filter(
        (d) => d.offsetParent !== null,
      );
      for (let i = dialogs.length - 1; i >= 0; i -= 1) {
        const d = dialogs[i];
        // FB's audience sheet is a radiogroup: each option's text lives in
        // a <label> wrapping the [role="radio"]. Clicking the label toggles
        // it; clicking the inner span does nothing.
        const row = [
          ...d.querySelectorAll(
            'label, [role="radio"], [role="option"], [role="menuitemradio"], [role="menuitem"]',
          ),
        ].find((e) => {
          const t = (e.innerText || "").trim();
          return t === label || t.startsWith(`${label}\n`);
        });
        if (row) {
          row.click();
          return true;
        }
      }
      return false;
    }, targetLabel);
    await page.waitForTimeout(1200);
    if (!clicked) {
      await page.keyboard.press("Escape").catch(() => {});
      await page.waitForTimeout(500);
      return false;
    }

    // The audience sheet is a pane inside the composer dialog and needs a
    // Done/Save confirm. Search the dialog containing the sheet — the last
    // visible dialog can be an unrelated empty shell.
    for (let i = 0; i < 6; i += 1) {
      const done = await page.evaluate(() => {
        const dialogs = [
          ...document.querySelectorAll('div[role="dialog"]'),
        ].filter((d) => d.offsetParent !== null);
        const sheet = dialogs.find((d) =>
          (d.innerText || "").includes("Who can see your post"),
        );
        if (!sheet) return "closed";
        const btn = [...sheet.querySelectorAll('[role="button"], button')].find(
          (e) =>
            ["Done", "Save", "Confirm"].includes((e.innerText || "").trim()),
        );
        if (btn) {
          btn.click();
          return "clicked";
        }
        return "waiting";
      });
      if (done === "closed") break;
      await page.waitForTimeout(600);
    }
    return true;
  } catch (_) {
    return false;
  }
}

/** Find and click the "Post" button in the composer dialog. */
async function clickPost() {
  // Dismiss hashtag/mention autocomplete — typing a message ending in a
  // "#tag" leaves the suggestion listbox open, and it overlays the
  // Next/Post button so it can never be found or clicked. Only press
  // Escape when such a popup is actually open (Escape on a clean
  // composer would close the whole dialog and lose the draft).
  const suggestionOpen = await page
    .locator(
      'div[role="dialog"] [role="listbox"], ' +
        'div[role="dialog"] [role="menu"], ' +
        '[role="listbox"]:has-text("#"), ' +
        'ul:has([role="option"]):visible',
    )
    .first()
    .isVisible()
    .catch(() => false);
  if (suggestionOpen) {
    await page.keyboard.press("Escape").catch(() => {});
    await page.waitForTimeout(800);
  }

  // Multi-step composer (rolled out ~Sep 2026): "Next" advances through
  // intermediate review screens (the video flow adds a trim/review step)
  // until the final screen whose primary button is "Post". Matched via
  // innerText + on-screen rect — Facebook renders off-canvas decoy
  // buttons (x<0, empty text, aria-label only) that Playwright's
  // aria/has-text locators happily click instead of the real one.
  const clickComposerButton = async (label) =>
    page.evaluate((wanted) => {
      const dialogs = [...document.querySelectorAll('div[role="dialog"]')].filter(
        (d) => d.offsetParent !== null,
      );
      for (const d of dialogs) {
        const el = [...d.querySelectorAll('button, [role="button"]')].find((e) => {
          const r = e.getBoundingClientRect();
          return (
            (e.innerText || "").trim() === wanted &&
            r.width > 0 &&
            r.x >= 0 &&
            !e.disabled &&
            e.getAttribute("aria-disabled") !== "true"
          );
        });
        if (el) {
          el.click();
          return true;
        }
      }
      return false;
    }, label);

  let idle = 0;
  for (let i = 0; i < 14 && idle < 4; i++) {
    if (await clickComposerButton("Post")) {
      await page.waitForTimeout(2000);
      return true;
    }
    if (await clickComposerButton("Next")) {
      idle = 0;
      await page.waitForTimeout(2500);
      continue;
    }
    // Neither button found — video may still be processing; retry briefly.
    idle++;
    await page.waitForTimeout(1500);
  }
  // Exact accessible-name match first — :has-text("Post") also matches
  // "Add to your post" and similar controls.
  const dialogPost = page
    .locator('div[role="dialog"]')
    .getByRole("button", { name: "Post", exact: true })
    .first();
  if (await dialogPost.isVisible().catch(() => false)) {
    await dialogPost.click();
    await page.waitForTimeout(2000);
    return true;
  }
  const pagePost = page
    .getByRole("button", { name: "Post", exact: true })
    .first();
  if (await pagePost.isVisible().catch(() => false)) {
    await pagePost.click();
    await page.waitForTimeout(2000);
    return true;
  }
  // Fallback: any button whose trimmed text is exactly "Post"
  const exact = await page
    .evaluate(() => {
      const els = [...document.querySelectorAll('button, [role="button"]')];
      const el = els.find(
        (e) =>
          (e.innerText || "").trim() === "Post" &&
          e.offsetParent !== null &&
          e.getBoundingClientRect().x >= 0,
      );
      if (el) {
        el.click();
        return true;
      }
      return false;
    })
    .catch(() => false);
  if (exact) {
    await page.waitForTimeout(2000);
    return true;
  }
  return false;
}

/** After posting, confirm the post actually landed: load the own-profile
 * feed, look for the message's first non-empty line in a post unit, and
 * return its permalink. Returns null when not found — callers must not
 * claim success without it (publishing.py treats a missing post id/url as
 * a failed publish, and earlier "posted:true" responses produced false
 * positives that were recorded as published but never appeared). */
/** Pre-publish dedup (owner rule: no duplicated posts): if an identical
 * caption already reached the Content Library within the last 15 minutes,
 * a previous attempt succeeded but its verification false-negatived —
 * re-posting now would create the duplicate the retry was meant to avoid.
 * Returns the library record ({ postId, contentId }) or null. */
async function findRecentDuplicate(message) {
  const needle = (message || "")
    .split("\n")
    .map((l) => l.trim())
    .find(Boolean);
  const probe = needle ? needle.slice(0, 60) : null;
  if (!probe) return null;
  return verifyViaContentLibrary(probe, Date.now() - 15 * 60 * 1000);
}

function respondWithDuplicate(res, lib) {
  return res.json({
    status: "ok",
    posted: true,
    deduplicated: true,
    url: `https://www.facebook.com/content/insights/?content_id=${encodeURIComponent(lib.contentId)}`,
    post_id: lib.postId,
    message: "Identical post already published — returning existing record",
  });
}

async function verifyPosted(message, attemptAt) {
  try {
    const needle = (message || "")
      .split("\n")
      .map((l) => l.trim())
      .find(Boolean);
    // Media posts can carry no caption — verify by freshness of the top
    // feed unit alone instead of matching text.
    const probe = needle ? needle.slice(0, 60) : null;
    await page.goto("https://www.facebook.com/me", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle(10000);
    // Capture the resolved profile URL now — after the content-library
    // fallback navigates away, page.url() is the dashboard path and building
    // `/<slug>/posts/<id>` from it yields a dead dashboard URL.
    const meUrl = new URL(page.url());
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const found = await page.evaluate((probe) => {
        const units = [
          ...document.querySelectorAll(
            'div[role="article"], div[data-pagelet*="FeedUnit"]',
          ),
        ];
        // A matching unit only counts when its timestamp is fresh —
        // otherwise a previous post sharing the same opening line would be
        // claimed as the one we just tried to publish.
        const isFresh = (u) =>
          [...u.querySelectorAll("a[href], span")].some((e) => {
            const t = (e.innerText || "").trim();
            if (/^(just now|now|\d+\s?(s|m|min)s?\.?|a minute ago)$/i.test(t)) {
              return true;
            }
            const al = e.getAttribute && e.getAttribute("aria-label");
            if (al) {
              const d = Date.parse(al);
              if (!Number.isNaN(d) && Date.now() - d < 15 * 60 * 1000) {
                return true;
              }
            }
            return false;
          });
        // Units render newest-first — once one is stale, nothing newer
        // follows, so bail instead of claiming an old post's permalink.
        for (const u of units) {
          if (!isFresh(u)) break;
          if (probe && !(u.innerText || "").includes(probe)) continue;
          const link = [...u.querySelectorAll("a[href]")].find((a) =>
            /\/posts\/|pfbid|story_fbid|\/reel\//.test(a.href),
          );
          return link ? link.href : location.href;
        }
        return null;
      }, probe);
      if (found)
        return {
          url: found,
          postId: found.split("?")[0].split("/").filter(Boolean).pop(),
        };
      // Feed can lag a few seconds behind a successful Post click — a false
      // negative here makes the queue retry and publish a duplicate.
      await page.waitForTimeout(4000);
      await page.reload({ waitUntil: "domcontentloaded" }).catch(() => {});
      await settle(8000);
    }
    // The new profile feed ships no article/FeedUnit markers and obfuscates
    // timestamps — the unit scan above can't see anything. The professional
    // dashboard content library renders real rows: status "Published",
    // a same-day timestamp, and a content_id whose decoded payload carries
    // the post id. Composer posts on a pro-mode profile are feed-distribution
    // objects — the numeric id is a Content Library id, not a story_fbid, so
    // /<slug>/posts/<id> and story.php links 404. The row's insights URL is
    // the only link Facebook itself provides that resolves to the object.
    const lib = await verifyViaContentLibrary(probe, attemptAt);
    if (!lib) return null;
    const insightsUrl = `https://www.facebook.com/content/insights/?content_id=${encodeURIComponent(lib.contentId)}`;
    const postUrl = (meUrl.pathname === "/profile.php" && meUrl.searchParams.get("id"))
      ? `https://www.facebook.com/story.php?story_fbid=${lib.postId}&id=${meUrl.searchParams.get("id")}`
      : `https://www.facebook.com${meUrl.pathname.replace(/\/?$/, "/")}posts/${lib.postId}`;
    await page
      .goto(postUrl, { waitUntil: "domcontentloaded", timeout: 60000 })
      .catch(() => {});
    await settle(5000);
    const canonical = page.url();
    // Media posts can still redirect to a real permalink (/reel/<id>,
    // pfbid, /videos/<id>) — prefer it when Facebook actually rewrote the
    // URL; otherwise the insights URL is the truthful fallback, never the
    // dead constructed one. postId stays the Content Library id either way —
    // it is the only stable identifier these objects expose.
    const finalUrl =
      canonical !== postUrl &&
      /\/reel\/|\/posts\/|pfbid|story_fbid|\/videos\//.test(canonical)
        ? canonical
        : insightsUrl;
    return { url: finalUrl, postId: lib.postId };
  } catch (_) {
    return null;
  }
}

/** Content-library verification: the dashboard table lists each post with
 * "Published • Today at H:MM AM" and links to
 * /content/insights/?content_id=<b64>. The decoded content_id ends with the
 * numeric post id. Freshness guard: the row's publish time must parse and be
 * >= attemptAt (clock skew tolerated) — otherwise a same-day post sharing
 * the caption prefix, or any row for a captionless post, would be falsely
 * claimed as the new publish. */
async function verifyViaContentLibrary(probe, attemptAt) {
  try {
    await page.goto(
      "https://www.facebook.com/professional_dashboard/content/content_library/",
      { waitUntil: "domcontentloaded", timeout: 60000 },
    );
    await page
      .waitForSelector('a[href*="content_id="]', { timeout: 12000 })
      .catch(() => {});
    await settle(5000);
    return await page.evaluate(
      ({ probe, attemptAt }) => {
        const rowTime = (text) => {
          let m = /(?:just\s*now|now)/i.exec(text);
          if (m) return Date.now();
          m = /(\d+)\s*(?:s(?:ec)?|sec(?:ond)?s?)\s*ago/i.exec(text);
          if (m) return Date.now() - Number(m[1]) * 1000;
          m = /(\d+)\s*(?:m|min|mins|minutes?)\s*ago/i.exec(text);
          if (m) return Date.now() - Number(m[1]) * 60 * 1000;
          m = /(\d+)\s*(?:h|hr|hrs|hours?)\s*ago/i.exec(text);
          if (m) return Date.now() - Number(m[1]) * 3600 * 1000;
          m =
            /(today|yesterday)\s+at\s+(\d{1,2}):(\d{2})\s*([ap]m)/i.exec(text);
          if (m) {
            const d = new Date();
            if (m[1].toLowerCase() === "yesterday")
              d.setDate(d.getDate() - 1);
            let h = Number(m[2]) % 12;
            if (m[4].toLowerCase() === "pm") h += 12;
            d.setHours(h, Number(m[3]), 0, 0);
            return d.getTime();
          }
          return null;
        };
        const anchors = [...document.querySelectorAll('a[href*="content_id="]')];
        for (const a of anchors) {
          const text = (a.innerText || "").replace(/\s+/g, " ");
          if (!/published/i.test(text)) continue;
          if (probe && !text.includes(probe)) continue;
          const t = rowTime(text);
          // 90s skew — the row clock and attempt clock are both local.
          if (t === null || (attemptAt && t < attemptAt - 90 * 1000)) continue;
          const m = /content_id=([^&"]+)/.exec(
            a.getAttribute("href") || a.href || "",
          );
          if (!m) continue;
          try {
            const contentId = decodeURIComponent(m[1]);
            const ids = atob(contentId).match(/\d{8,}/g);
            if (ids && ids.length)
              return { postId: ids[ids.length - 1], contentId };
          } catch (_) {
            /* decode failures skip this row */
          }
        }
        return null;
      },
      { probe, attemptAt },
    );
  } catch (_) {
    return null;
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

// Health check
app.get("/health", (req, res) => {
  res.json({
    status: "ok",
    service: "facebook-browser-sidecar",
    has_session: !!storageState,
    active_page_id: activePageId,
  });
});

// Session
app.post("/session", authLimiter, handleSetSession);
app.get("/session", handleCheckSession);
app.post("/login", authLimiter, handleLogin);

// Deep session validation — navigates to the feed and checks for the
// profile picker page.  More expensive than GET /session but gives a
// definitive answer about whether the session is usable.
app.get("/session/validate", async (req, res) => {
  try {
    await ensureBrowser();
    await page.goto("https://www.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await settle();
    const loggedIn = await isLoggedIn();
    const url = page.url();
    let bodySnippet = "";
    try {
      bodySnippet = (await page.innerText("body")).slice(0, 200);
    } catch (_) {}
    // Match isLoggedIn() detection: URL param OR page content indicators.
    const isProfilePicker =
      url.includes("crypted_string=") ||
      bodySnippet.includes("Continue as ") ||
      bodySnippet.includes("Use another profile");
    res.json({
      status: "ok",
      logged_in: loggedIn,
      url,
      profile_picker: isProfilePicker,
      body_snippet: bodySnippet,
      active_page_id: activePageId,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Personal profile
app.get("/profile", handleReadProfile);
app.post("/profile/bio", handleUpdateBio);
app.post("/profile/picture", handleUploadPicture);
app.post("/profile/cover", handleUploadCover);
app.post("/profile/website", handleUpdateWebsite);
app.post("/profile/work", handleUpdateWork);
app.post("/profile/education", handleUpdateEducation);
app.post("/profile/location", handleUpdateLocation);
app.post("/profile/quotes", handleUpdateQuotes);
app.post("/profile/contact", handleUpdateContact);
app.get("/profile/cookies", handleExportCookies);

// Personal posting
app.post("/post/text", handlePostText);
app.post("/post/photo", handlePostPhoto);
app.post("/post/link", handlePostLink);
app.post("/post/video", handlePostVideo);

// Page mode
app.get("/pages", handleListPages);
app.post("/page/:page_id/use", handleUsePage);
app.post("/page/post/text", handlePagePostText);
app.post("/page/post/photo", handlePagePostPhoto);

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

// Debug: inspect HTML around a text label
app.get("/debug/inspect", async (req, res) => {
  try {
    await ensureBrowser();
    const searchText = req.query.text || "Bio";
    const html = await page.evaluate((searchText) => {
      const results = [];
      const walker = document.createTreeWalker(
        document.body,
        NodeFilter.SHOW_TEXT,
      );
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (node.textContent && node.textContent.trim() === searchText) {
          // Walk up to find a container with edit controls
          let el = node.parentElement;
          for (let i = 0; i < 5 && el; i++) {
            const editBtns = el.querySelectorAll(
              '[role="button"], button, a[href]',
            );
            if (editBtns.length > 0) {
              results.push({
                level: i,
                tag: el.tagName,
                class: (el.className || "").toString().substring(0, 100),
                role: el.getAttribute("role"),
                html: el.outerHTML.substring(0, 800),
                buttons: Array.from(editBtns).map((b) => ({
                  tag: b.tagName,
                  text: (b.innerText || "").substring(0, 50),
                  role: b.getAttribute("role"),
                  ariaLabel: b.getAttribute("aria-label"),
                  href: b.getAttribute("href"),
                })),
              });
              break;
            }
            el = el.parentElement;
          }
        }
      }
      return results;
    }, searchText);
    res.json({ url: page.url(), searchText, results: html });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: list all textareas and contenteditable elements
app.get("/debug/inputs", async (req, res) => {
  try {
    await ensureBrowser();
    const inputs = await page.evaluate(() => {
      const results = [];
      document
        .querySelectorAll(
          'textarea, [contenteditable="true"], input[type="text"], input[type="email"], input[type="tel"], input[type="url"]',
        )
        .forEach((el) => {
          results.push({
            tag: el.tagName,
            type: el.getAttribute("type"),
            ariaLabel: el.getAttribute("aria-label"),
            placeholder: el.getAttribute("placeholder"),
            name: el.getAttribute("name"),
            id: el.id,
            className: (el.className || "").toString().substring(0, 80),
            visible: el.offsetParent !== null,
            text: (el.innerText || el.value || "").substring(0, 50),
          });
        });
      return results;
    });
    res.json({ url: page.url(), inputs });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: get raw HTML of a section matching text
app.get("/debug/html", async (req, res) => {
  try {
    await ensureBrowser();
    const searchText = req.query.text || "";
    const contextLines = parseInt(req.query.context || "3");
    const html = await page.evaluate(
      ({ searchText, contextLines }) => {
        if (!searchText) return document.body.outerHTML.substring(0, 5000);
        const walker = document.createTreeWalker(
          document.body,
          NodeFilter.SHOW_TEXT,
        );
        while (walker.nextNode()) {
          const node = walker.currentNode;
          if (node.textContent && node.textContent.includes(searchText)) {
            let el = node.parentElement;
            for (let i = 0; i < contextLines && el; i++) el = el.parentElement;
            if (el) return el.outerHTML.substring(0, 5000);
          }
        }
        return "Text not found";
      },
      { searchText, contextLines },
    );
    res.json({ url: page.url(), html });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: list all buttons/links with their text
app.get("/debug/buttons", async (req, res) => {
  try {
    await ensureBrowser();
    const buttons = await page.evaluate(() => {
      const results = [];
      document
        .querySelectorAll('[role="button"], button, a[href]')
        .forEach((el) => {
          if (el.offsetParent !== null) {
            const text = (el.innerText || "").trim();
            if (text && text.length < 80) {
              results.push({
                tag: el.tagName,
                text,
                role: el.getAttribute("role"),
                ariaLabel: el.getAttribute("aria-label"),
                href: el.getAttribute("href"),
                testid: el.getAttribute("data-testid"),
              });
            }
          }
        });
      return results.slice(0, 100);
    });
    res.json({ url: page.url(), count: buttons.length, buttons });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: full-page screenshot (base64)
app.get("/debug/screenshot", async (req, res) => {
  try {
    await ensureBrowser();
    const fullPage = req.query.full === "true";
    const buf = await page.screenshot({ type: "png", fullPage });
    res.set("Content-Type", "image/png");
    res.send(buf);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: navigate to a URL
app.post("/debug/navigate", async (req, res) => {
  try {
    const { url } = req.body;
    if (!url) return res.status(400).json({ error: "url is required" });
    await ensureBrowser();
    lastNavAttempt = null; // fresh flow — drop any stale attempt URL
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
    await settle();
    res.json({ status: "ok", url: page.url(), loggedIn: await isLoggedIn() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: last main-frame navigation attempt URL + committed page URL.
// `attempted` survives failed navigations (chrome-error pages) where
// page.url() no longer shows the real target — used by instagram_reauth
// to recover the OAuth callback code+state.
app.get("/debug/navigation-attempt", async (req, res) => {
  try {
    await ensureBrowser();
    res.json({ attempted: lastNavAttempt || null, url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Debug: evaluate JavaScript in the page
app.post("/debug/eval", async (req, res) => {
  try {
    const { script } = req.body;
    if (!script) return res.status(400).json({ error: "script is required" });
    await ensureBrowser();
    const result = await page.evaluate(script);
    res.json({ status: "ok", result });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// List every page in the context (main + popups) so debug flows can find
// OAuth/onboarding windows the single `page` handle can't see.
app.get("/debug/pages", async (req, res) => {
  try {
    await ensureBrowser();
    const pages = await Promise.all(
      context.pages().map(async (p, i) => ({
        index: i,
        url: p.url(),
        title: await p.title().catch(() => ""),
        active: p === page,
      })),
    );
    res.json({ status: "ok", pages });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Switch the active `page` handle to another context page by index
// (from /debug/pages). All /debug/* endpoints then drive that page.
app.post("/debug/activate", async (req, res) => {
  try {
    const { index } = req.body || {};
    await ensureBrowser();
    const pages = context.pages();
    const i = Number.isInteger(index) ? index : pages.length - 1;
    if (i < 0 || i >= pages.length) {
      return res.status(400).json({ error: `index ${i} out of range (${pages.length} pages)` });
    }
    page = pages[i];
    res.json({ status: "ok", index: i, url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Trusted click via CDP input — synthetic JS clicks are ignored by
// Facebook's profile picker, but real Playwright clicks are trusted.
app.post("/debug/click", async (req, res) => {
  try {
    const { selector, text, x, y } = req.body;
    await ensureBrowser();
    if (typeof x === "number" && typeof y === "number") {
      await page.mouse.click(x, y);
    } else if (selector) {
      const loc = text
        ? page.locator(selector).filter({ hasText: text })
        : page.locator(selector);
      await loc.first().click({ timeout: 10000 });
    } else if (text) {
      await page
        .getByText(text, { exact: false })
        .first()
        .click({ timeout: 10000 });
    } else {
      return res
        .status(400)
        .json({ error: "selector, text, or x/y required" });
    }
    res.json({ status: "ok", url: page.url() });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Graceful shutdown
process.on("SIGTERM", async () => {
  await closeBrowser();
  process.exit(0);
});

// Export ALL context cookies (including httpOnly, cross-domain).
// Optional ?domain=instagram.com filter to scope to a specific domain.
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

// ── Mobile-web login lane (m.facebook.com, real DOM) ──────────────────────
// Research (mautrix-facebook / fbchat / facebook-chat-api): the mobile-web
// surface has a far smaller bot signature than the desktop login form, and
// the "approve from another device" flow completes server-side — the jar
// gets c_user/xs without any pending page needing to survive a restart.
// m.facebook.com is now a JS-rendered SPA (no usable <form> in HTML) and
// plain GETs from non-browser clients get a 400, so this lane drives a REAL
// page in a second Playwright context with a mobile UA. On success the
// cookies are transferred into the desktop context and saveSession() runs.

const MB_UA =
  "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36";
const MB_SESSION_FILE =
  process.env.MB_SESSION_FILE || "/data/fb-session-mobile.json";
let mbCtx = null;
let mbPage = null;
let mbLogin = { stage: "idle", checkpointUrl: null };

async function mbSaveState() {
  try {
    if (!mbCtx) return;
    const state = await mbCtx.storageState();
    fs.writeFileSync(
      MB_SESSION_FILE,
      JSON.stringify({
        storageState: state,
        checkpointUrl: mbLogin.checkpointUrl || null,
        stage: mbLogin.stage,
        savedAt: Date.now(),
      }),
    );
  } catch (_) {}
}

async function mbLoadState() {
  try {
    if (!fs.existsSync(MB_SESSION_FILE)) return null;
    return JSON.parse(fs.readFileSync(MB_SESSION_FILE, "utf-8"));
  } catch (_) {
    return null;
  }
}

async function ensureMobile() {
  if (mbPage && !mbPage.isClosed()) return mbPage;
  const saved = await mbLoadState();
  const ctxOptions = {
    userAgent: MB_UA,
    viewport: { width: 412, height: 915 },
    isMobile: true,
    hasTouch: true,
    locale: "en-US",
    timezoneId: "Europe/Athens",
    extraHTTPHeaders: { "Accept-Language": "en-US,en;q=0.9" },
  };
  if (saved && saved.storageState) {
    ctxOptions.storageState = {
      cookies: (saved.storageState.cookies || []).filter((c) =>
        /(^|\.)facebook\.com$/.test(c.domain.replace(/^\./, "")),
      ),
      origins: [],
    };
  }
  mbCtx = await browser.newContext(ctxOptions);
  mbPage = await mbCtx.newPage();
  if (mbLogin.stage === "idle" && saved && saved.stage === "2fa") {
    mbLogin = { stage: "2fa", checkpointUrl: saved.checkpointUrl || null };
    if (saved.checkpointUrl) {
      await mbPage
        .goto(saved.checkpointUrl, {
          waitUntil: "domcontentloaded",
          timeout: 60000,
        })
        .catch(() => {});
    }
  }
  return mbPage;
}

async function mbHasSession() {
  if (!mbCtx) return false;
  const cs = await mbCtx.cookies(["https://www.facebook.com", "https://m.facebook.com"]);
  return cs.some((c) => c.name === "c_user" && c.value);
}

async function mbTransferSession() {
  // Copy the mobile lane's auth cookies into the desktop context so the
  // normal /session + publishing paths see a logged-in browser.
  const cs = await mbCtx.cookies(["https://www.facebook.com"]);
  const auth = cs.filter((c) =>
    ["c_user", "xs", "datr", "fr", "sb", "wd"].includes(c.name),
  );
  if (auth.length) await context.addCookies(auth);
}

async function mbFinishLogin() {
  mbLogin = { stage: "ok" };
  await mbTransferSession();
  await page.goto("https://www.facebook.com/", {
    waitUntil: "domcontentloaded",
    timeout: 60000,
  });
  await settle();
  const loggedIn = await isLoggedIn();
  if (loggedIn) await saveSession();
  return loggedIn;
}

async function mbClassify(p) {
  // Returns "ok" | "2fa" | "failed:<reason>"
  const url = p.url();
  if (await mbHasSession()) return "ok";
  if (/checkpoint|two_factor|approvals|login\/approvals|confirm/i.test(url))
    return "2fa";
  try {
    const state = await p.evaluate(() => {
      const inputs = [...document.querySelectorAll("input")].map(
        (i) => i.name || i.id || "",
      );
      const text = (document.body?.innerText || "").slice(0, 3000);
      return { inputs, text, title: document.title || "" };
    });
    if (state.inputs.some((n) => /approvals_code|code/i.test(n)) ||
        /approvals code|confirmation code|enter the code|approve this login/i.test(state.text) ||
        /passkey|try another way|choose a way to confirm|notification on another device/i.test(state.text) ||
        (/use another profile/i.test(state.text) && /create new account/i.test(state.text)))
      return "2fa";
    if (/incorrect|wrong password|invalid|try again|too many/i.test(state.text))
      return "failed:credentials-or-throttle";
    if (/captcha|verify you/i.test(state.text)) return "failed:captcha";
  } catch (_) {}
  return `failed:landing ${url.slice(0, 80)}`;
}

async function mbDismissConsent(p) {
  // The EU cookie dialog renders as an overlay that intercepts pointer
  // events — a DOM click bypasses the hit-test entirely.
  try {
    await p.waitForSelector('[data-testid="cookie-policy-manage-dialog"]', {
      timeout: 8000,
    });
  } catch (_) {}
  const clicked = await p.evaluate(() => {
    const sels = [
      'button[data-cookiebanner="accept_only_essential_button"]',
      'button[data-testid="cookie-policy-manage-dialog-decline-button"]',
      '[role="button"]:has-text("Decline optional")',
    ];
    for (const sel of sels) {
      // :has-text is not valid inside querySelector — match by text instead
      const btns = [...document.querySelectorAll("button, [role=button]")];
      const hit = btns.find((b) =>
        sel.includes("has-text")
          ? /decline optional|essential only/i.test(b.innerText || "")
          : b.matches(sel),
      );
      if (hit) {
        hit.click();
        return true;
      }
    }
    // last resort: nuke the overlay node so it can't intercept
    const dlg = document.querySelector(
      '[data-testid="cookie-policy-manage-dialog"]',
    );
    if (dlg) dlg.remove();
    return !!dlg;
  });
  if (clicked) await p.waitForTimeout(1000);
}

async function mbTap(p, text) {
  // role=radio rows only flip aria-checked on a DOM click(); role=button
  // controls need real pointer events (DOM click() is ignored by the SPA).
  const isRadio = /notification on another/i.test(text);
  if (isRadio) {
    const found = await p
      .evaluate((t) => {
        const el = [...document.querySelectorAll('[role="radio"]')].find(
          (e) => (e.innerText || "").includes(t),
        );
        if (!el) return false;
        el.click();
        return true;
      }, text)
      .catch(() => false);
    if (!found) return false;
    await p.waitForTimeout(1500);
    return true;
  }
  const loc = p
    .locator(
      '[role="button"]:has-text("' + text + '"):visible, ' +
        'button:has-text("' + text + '"):visible, ' +
        'a:has-text("' + text + '"):visible',
    )
    .last();
  if (!(await loc.count())) return false;
  await loc.tap({ timeout: 8000 }).catch(() =>
    loc.click({ timeout: 8000 }).catch(() => {}),
  );
  await p.waitForTimeout(3500);
  return true;
}

async function mbRealClick(p, text) {
  // Coordinate-level click: finds the element containing `text`, scrolls
  // it into view and clicks its center with real mouse events — bypasses
  // whatever role/tag the SPA used.
  const box = await p
    .evaluate((t) => {
      const els = [
        ...document.querySelectorAll(
          '[role="button"], [role="radio"], [role="link"], button, a, div[tabindex]',
        ),
      ];
      const el = els.find((e) => {
        const tx = (e.innerText || "").trim();
        return tx === t || tx.startsWith(t);
      });
      if (!el) return null;
      el.scrollIntoView({ block: "center" });
      const r = el.getBoundingClientRect();
      return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
    }, text)
    .catch(() => null);
  if (!box) return false;
  if (p.touchscreen) await p.touchscreen.tap(box.x, box.y);
  else await p.mouse.click(box.x, box.y);
  await p.waitForTimeout(1500);
  return true;
}

// Walk the post-password auth gauntlet: passkey prompt -> "Try another
// way" -> pick "Notification on another device" -> Continue -> the page
// waits for the phone approval (same push the desktop flow emits).
async function mbAdvance2fa(p) {
  for (let i = 0; i < 8; i++) {
    if (await mbHasSession()) return "ok";
    const cls = await mbClassify(p);
    if (cls !== "2fa") return cls;
    const text = await p
      .evaluate(() => (document.body?.innerText || "").slice(0, 4000))
      .catch(() => "");
    console.log(`mbAdvance2fa[${i}] text=${text.replace(/\s+/g, " ").slice(0, 160)}`);
    // Profile picker ("Continue as <name>" / "Use another profile") —
    // tap Continue to complete the restored session.
    if (/use another profile/i.test(text) && /create new account/i.test(text)) {
      const c = await mbTap(p, "Continue");
      console.log(`mbAdvance2fa picker continue tap=${c}`);
      if (c) continue;
      return "failed:2fa-picker-no-continue";
    }
    // Waiting-for-approval screen — stop here, the phone push is out.
    if (/check your notifications on another device|waiting for approval|we sent a notification/i.test(text))
      return "2fa";
    if (/notification on another device/i.test(text)) {
      // Options list: select the notification radio once (idempotent),
      // then Continue submits the choice.
      const checked = await p
        .evaluate(() => {
          const r = [...document.querySelectorAll('[role="radio"]')].find(
            (e) => /notification on another/i.test(e.innerText || ""),
          );
          return r ? r.getAttribute("aria-checked") === "true" : null;
        })
        .catch(() => null);
      if (checked !== true) {
        const n = await mbTap(p, "Notification on another device");
        console.log(`mbAdvance2fa notif tap=${n}`);
        if (!n) return "failed:2fa-no-notification-option";
        continue;
      }
      const c = await mbTap(p, "Continue");
      console.log(`mbAdvance2fa continue tap=${c}`);
      if (c) continue;
      return "failed:2fa-no-continue";
    }
    if (/try another way/i.test(text)) {
      const t = await mbTap(p, "Try another way");
      console.log(`mbAdvance2fa try-another-way tap=${t}`);
      if (!t) return "failed:2fa-no-try-another-way";
      continue;
    }
    if (/choose a way to confirm|available confirmation methods/i.test(text)) {
      // Options list rendered but notification row not matched yet — try
      // tapping the radio by partial text once more, else bail.
      if (!(await mbTap(p, "Notification on another")))
        return "failed:2fa-options-unmatched";
      continue;
    }
    if (/continue/i.test(text) && /confirm|approve|notification/i.test(text)) {
      const c = await mbTap(p, "Continue");
      console.log(`mbAdvance2fa continue tap=${c}`);
      if (c) continue;
    }
    // Waiting-for-approval screen or a code prompt — hand to caller.
    if (/check your|we sent|approve the login|enter the code|backup code|whatsapp/i.test(text))
      return "2fa";
    return "2fa";
  }
  return "2fa";
}

app.post("/login-mobile", authLimiter, async (req, res) => {
  const { username, password } = req.body || {};
  if (!username || !password) {
    return res.status(400).json({ error: "username and password required" });
  }
  try {
    await ensureBrowser();
    const p = await ensureMobile();
    await p.goto("https://m.facebook.com/", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    await p.waitForTimeout(3500);
    await mbDismissConsent(p);
    await p.fill('input[name="email"], input#email', username, {
      timeout: 15000,
    });
    await p.fill('input[name="pass"], input#pass', password, {
      timeout: 15000,
    });
    const submit = p.locator(
      '[role="button"]:has-text("Log in"):visible, [role="button"]:has-text("Σύνδεση"):visible, button[type="submit"]:visible',
    ).last();
    await submit.tap({ timeout: 15000 }).catch(() =>
      submit.click({ timeout: 15000 }),
    );
    // Meta's SPA transitions are slow — poll the DOM until it leaves the
    // login form or a gate appears (max ~20s).
    let cls = "failed:timeout";
    for (let i = 0; i < 10; i++) {
      await p.waitForTimeout(2500);
      cls = await mbClassify(p);
      if (cls !== "failed:landing" && !cls.startsWith("failed:landing")) break;
      const stillLogin = await p
        .evaluate(() => !!document.querySelector('input[name="pass"]'))
        .catch(() => false);
      if (!stillLogin) break;
    }
    console.log(`login-mobile interim cls=${cls}`);
    if (cls === "2fa") cls = await mbAdvance2fa(p);
    console.log(`login-mobile -> ${cls} @ ${p.url().slice(0, 100)}`);
    if (cls === "ok") {
      const loggedIn = await mbFinishLogin();
      return res.json({ status: "ok", logged_in: loggedIn, lane: "mobile" });
    }
    if (cls === "2fa") {
      mbLogin = { stage: "2fa", checkpointUrl: p.url() };
      await mbSaveState();
      return res.json({
        status: "ok",
        logged_in: false,
        two_factor_required: true,
        lane: "mobile",
        message: "2FA — POST /login-mobile/code {code} or poll /login-mobile/poll",
      });
    }
    mbLogin = { stage: "failed" };
    return res.json({
      status: "ok",
      logged_in: false,
      lane: "mobile",
      message: cls,
    });
  } catch (err) {
    return res.status(500).json({ error: err.message });
  }
});

app.post("/login-mobile/code", authLimiter, async (req, res) => {
  const { code } = req.body || {};
  if (!code) return res.status(400).json({ error: "code required" });
  try {
    await ensureBrowser();
    await ensureMobile();
  } catch (_) {}
  if (mbLogin.stage !== "2fa" || !mbPage) {
    return res.status(409).json({ error: "no pending mobile 2FA" });
  }
  try {
    const p = mbPage;
    const input = p.locator(
      'input[name="approvals_code"], input#approvals_code, input[inputmode="numeric"], input[type="tel"], input[name*="code" i]',
    );
    if (await input.count()) {
      await input.first().fill(String(code));
      await p.click(
        'button[type="submit"], button:has-text("Continue"), button:has-text("Next"), button:has-text("Submit"), button:has-text("Confirm")',
        { timeout: 10000 },
      ).catch(() => {});
    } else {
      // Approved-machine pattern (facebook-chat-api #548): an empty
      // verification_code completes login once another device approved.
      await p.reload({ waitUntil: "domcontentloaded", timeout: 60000 }).catch(() => {});
      await p.waitForTimeout(3000);
    }
    await p.waitForLoadState("domcontentloaded", { timeout: 60000 }).catch(() => {});
    await p.waitForTimeout(4000);
    const cls = await mbClassify(p);
    mbLogin.checkpointUrl = p.url();
    await mbSaveState();
    console.log(`login-mobile/code -> ${cls} @ ${p.url().slice(0, 100)}`);
    if (cls === "ok") {
      const loggedIn = await mbFinishLogin();
      return res.json({ status: "ok", logged_in: loggedIn, lane: "mobile" });
    }
    return res.json({
      status: "ok",
      logged_in: false,
      two_factor_required: cls === "2fa",
      lane: "mobile",
      message: cls === "2fa" ? "code rejected or still pending" : cls,
    });
  } catch (err) {
    return res.status(500).json({ error: err.message });
  }
});

app.get("/login-mobile/poll", async (req, res) => {
  try {
    await ensureBrowser();
    await ensureMobile();
  } catch (_) {}
  if (mbLogin.stage !== "2fa" || !mbPage) {
    return res.json({ stage: mbLogin.stage || "idle", pending: false });
  }
  try {
    const p = mbPage;
    // The waiting page updates itself; check the live DOM first and only
    // reload if it looks stuck on a dead challenge URL.
    let cls = await mbClassify(p);
    if (cls === "2fa") {
      // The gate may be mid-gauntlet (picker, passkey, options) rather
      // than the waiting screen — advance handles all of them and
      // returns "2fa" once the phone push is actually out.
      cls = await mbAdvance2fa(p);
    } else if (cls !== "ok") {
      // Profile-picker / welcome-back screen — click Continue once.
      let picked = await mbTap(p, "Continue");
      if (!picked) picked = await mbRealClick(p, "Continue");
      if (picked) {
        await p.waitForTimeout(4000);
        cls = await mbClassify(p);
      }
    }
    if (cls !== "ok" && cls !== "2fa") {
      await p.reload({ waitUntil: "domcontentloaded", timeout: 60000 }).catch(() => {});
      await p.waitForTimeout(3000);
      cls = await mbClassify(p);
    }
    if (cls === "ok") {
      const loggedIn = await mbFinishLogin();
      return res.json({ stage: "ok", pending: false, logged_in: loggedIn });
    }
    mbLogin.checkpointUrl = p.url();
    await mbSaveState();
    const snippet = await p
      .evaluate(() => (document.body?.innerText || "").replace(/\n+/g, " | ").slice(0, 300))
      .catch(() => "");
    let els = null;
    if (req.query.debug) {
      els = await p
        .evaluate(() =>
          [...document.querySelectorAll("[role=button],[role=link],button,a,[tabindex]")]
            .filter((e) => (e.innerText || "").trim())
            .slice(0, 30)
            .map((e) => ({
              tag: e.tagName,
              role: e.getAttribute("role"),
              text: (e.innerText || "").trim().slice(0, 50),
            })),
        )
        .catch(() => null);
    }
    return res.json({
      stage: cls === "2fa" ? "2fa" : "failed",
      pending: cls === "2fa",
      url: p.url().slice(0, 100),
      detail: cls === "2fa" ? undefined : cls,
      text: snippet,
      elements: els || undefined,
    });
  } catch (err) {
    return res.json({ stage: "2fa", pending: true, error: err.message });
  }
});

app.listen(PORT, () => {
  console.log(`Facebook browser sidecar listening on port ${PORT}`);
});
