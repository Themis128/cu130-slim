"""FB credential login via the DD MCP toolbox playwright lane.

Why this lane exists: the local debug Chrome (:9330 headless, relayed to
:9229) is RAM-starved and its renderer keeps dying on FB's React login
flow. The toolbox playwright server runs browser-side inside Docker and
rendered the login cleanly when CDP could not.

ONE SESSION RULE: the gateway's playwright browser resets when the client
disconnects. Login -> 2FA -> cookie extraction MUST happen inside a single
process holding the gateway stdio pipe.

Verified flow (2026-11-29):
  1. GET facebook.com/login/ — consent overlay may cover "Log in";
     dismiss "Decline optional cookies" FIRST or the click is swallowed.
  2. Identifier = phone +306977777838 (FB_LOGIN_ID). Gmail/cloudless
     emails resolve to different/no Meta accounts -> "isn't connected
     to an account".
  3. Submit lands on /two_step_verification/authentication/?encrypted_context
     which renders BLANK for 40s+ — FB's device-approval hold. Poll for
     either a code input (TOTP from META_TOTP_SECRET) or approve on the
     phone's FB app (settings -> password and security -> login alerts).
     /two_step_verification/two_factor/ direct-nav returns "Not Found" —
     the flow is bound to the authentication/ interstitial.
  4. On success, dump cookies (c_user, xs, fr, datr, sb) — inject into
     the debug-CDP profile + facebook-browser-sidecar with
     fb_session_heal.py's cookie-store helpers.

Env: FB_LOGIN_ID (falls back to +306977777838), FACEBOOK_PASSWORD,
     META_TOTP_SECRET (optional — if unset, waits for device approval).
Usage:  python3 fb_login_via_ddmcp.py [--dump-cookies PATH]
"""
import json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "..", "dd-mcp-toolbox", "scripts"))
from dd_mcp_daemon import connect  # noqa: E402

FB_LOGIN_ID = os.environ.get("FB_LOGIN_ID", "+306977777838")
FB_PASS = os.environ["FACEBOOK_PASSWORD"]
FB_TOTP = os.environ.get("META_TOTP_SECRET", "")

LOGIN_JS = """async (page) => {
  const out = {steps: []};
  const decline = page.getByRole('button', {name:/Decline optional cookies/i}).first();
  try { if (await decline.isVisible({timeout:4000})) { await decline.click(); await page.waitForTimeout(1500); } } catch(e){}
  await page.locator('input[name=email]').fill(%(uid)r);
  await page.locator('input[name=pass]').fill(%(pw)r);
  await page.getByRole('button', {name:/^Log in$/i}).first().click();
  try { await page.waitForURL(/two_|checkpoint|login\\/|facebook.com\\/$/, {timeout:20000}); } catch(e){}
  out.url = page.url();
  // The /authentication/ interstitial is FB's device-approval hold and
  // renders blank. Poll up to 90s for a code field OR approval navigation.
  const codeSel = 'input[name=approvals_code],input[name*=code],input[autocomplete=one-time-code]';
  for (let i = 0; i < 18; i++) {
    await page.waitForTimeout(5000);
    const u = page.url();
    if (!/two_step_verification|checkpoint/.test(u)) { out.resolved = u; break; }
    const inp = page.locator(codeSel).first();
    if (await inp.count() && await inp.isVisible().catch(()=>false)) {
      if (!%(totp)r) { out.needsCode = true; break; }
      await inp.fill(%(totp)r);
      const cont = page.getByRole('button', {name:/Continue|Submit|Verify|Log in/i}).first();
      if (await cont.count()) await cont.click(); else await inp.press('Enter');
      await page.waitForTimeout(10000);
      out.afterCode = page.url();
      break;
    }
    out.poll = i;
  }
  out.finalUrl = page.url();
  out.cookies = await page.context().cookies('https://www.facebook.com');
  return JSON.stringify(out);
}"""


def main(dump_path=None):
    import pyotp
    totp = pyotp.TOTP(FB_TOTP).now() if FB_TOTP else ""
    g = connect(profile="github")  # github profile includes playwright
    g.tool_text("playwright__browser_navigate",
                {"url": "https://www.facebook.com/login/"}, timeout=90)
    code = LOGIN_JS % {"uid": FB_LOGIN_ID, "pw": FB_PASS, "totp": totp}
    raw = g.tool_text("playwright__browser_run_code_unsafe",
                      {"code": code}, timeout=240)
    try:
        res = json.loads(raw[raw.index("{"):])
    except Exception:
        print("RAW:", raw[:800]); g.close(); return 1
    keep = {k: res.get(k) for k in
            ("steps", "url", "resolved", "needsCode", "afterCode", "finalUrl", "poll")}
    print(json.dumps(keep, indent=1))
    cookies = res.get("cookies", [])
    sess = [c for c in cookies if c["name"] in ("c_user", "xs", "fr", "datr", "sb")]
    if dump_path and sess:
        json.dump(sess, open(dump_path, "w"), indent=1)
        print(f"dumped {len(sess)} session cookies -> {dump_path}")
    elif sess:
        print(f"session cookies present: {[c['name'] for c in sess]}")
    g.close()
    return 0 if any(c["name"] == "c_user" for c in sess) else 2


if __name__ == "__main__":
    dp = sys.argv[sys.argv.index("--dump-cookies") + 1] if "--dump-cookies" in sys.argv else None
    sys.exit(main(dp))
