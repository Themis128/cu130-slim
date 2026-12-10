# instagram2 business_login OAuth lane — WORKING (2026-12-10)

Heals `login_type=business_login` IG rows (e.g. `t_baltzakis` 7155c5fd). App `Cloudless - IG`, client_id `1462851805249610`, redirect `social.cloudless.gr/api/v1/auth/oauth/instagram2/callback`.

## Mint the authorize URL (inside social-api)
```python
from app.core.security import create_access_token  # NOT app.services.token_service
tok = create_access_token({"sub": "680758b6-0c2a-4310-979e-079aeef27a0e"})  # user UUID, not team
GET http://localhost:8000/api/v1/auth/oauth/instagram2/authorize?team_id=10024d25-2ea4-40ea-86c6-ba89f515a2eb
# Authorization: Bearer <tok>  -> {"authorization_url": "https://www.instagram.com/oauth/authorize?..."}
```
The minted URL has NO force_authentication/enable_fb_login params — it is the plain OAuth lane.

## IG session (password lane — the ONLY working lane)
- The account-picker rows route via `login/device-based/oidc?app_id=1217981644879628` which is **reliably broken** ("Sorry, something went wrong"). NEVER click account rows.
- Password lane: picker → "Use another profile" → classic form → `INSTAGRAM_USERNAME_T_BALTZAKIS` + `INSTAGRAM_PASSWORD_T_BALTZAKIS` → TOTP from `INSTAGRAM_TOTP_SECRET_T_BALTZAKIS` (all via `app.services.secret_store.secret_store.get()` inside social-api — cols are key/value but values are ENCRYPTED, never raw-SQL them).
- Form mechanics: React ignores `el.value=`; use `el.focus()` + `document.execCommand('insertText',false,val)`, then `button[type=submit].click()`. Two-step: email field first, password appears after submit.
- **Cookie-consent modal was the silent click-eater** — always screenshot first (`/debug/screenshot`), never trust eval `getBoundingClientRect` coords. Scale screenshot→real: ×1.4286 (1344px preview → 1920 real).

## Consent drive (after session live)
Navigate authorize URL → `convert_to_professional_account` modal:
1. "Change" btn (964,344)
2. "Which best describes you" — Business card is NOT always pre-selected; click card (961,410) then Next (1217,699)
3. Business info → Next (1217,699)
4. Category radio (1215,318 for Personal blog) + Done (1216,699)
5. "Switch to a professional profile?" modal → Continue (961,483)
6. Contact info → "Don't use my contact info" (783,699)
7. Flow bounces to FB notifications (page-linking context) — just RE-NAVIGATE the authorize URL
8. `consent/?flow=ig_biz_login_oauth` → "Allow" (961,660) → callback `instagram account connected successfully`

## Verify
`docker exec social-api python3 /app/scripts/ig_lane_doctor.py report` — script lives at `/app/scripts/` INSIDE the container (host path `social-automation/backend/scripts/`).
Result 2026-12-10: t_baltzakis status=active, probe token-valid, publish lane OK.

## Gotchas
- `/debug/click` needs REAL screenshot coords; eval coords lied repeatedly on IG pages.
- FB-OIDC `fb_oidc/receiver` error pages are dead ends — session survives, re-navigate.
- `POST /session` on sidecar REPLACES the whole cookie context (wipes FB session) — only use with full merged storage_state.
- t_baltzakis `private_api_session_id` stored blob was stale/dead.
