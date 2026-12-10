---
name: ci-autofix-ops
description: The Gemini CLI CI auto-fix lane — quota anatomy (per-model free tiers), the model fallback chain, the quota preflight probe, and how to extend or debug the lane. Use when the auto-fix lane spams quota noise, dies silently, or a new free model/provider should be added.
---

# ci-autofix-ops

The `.github/workflows/gemini-ci-fix.yml` lane auto-fixes CI failures on PRs
(workflow_run trigger, 3-attempt cap, never touches master/forks/dependabot).

## Quota anatomy (verified 2026-12-10, web research)

- Gemini free-tier quotas are **per-model**. The gemini-cli default
  (gemini-3.8-flash) allows only **20 requests/day** — a single auto-fix agent
  loop exhausts it before noon.
- `gemini-2.5-flash` carries a much larger daily free allowance; the lane pins
  `--model` and falls back: `2.5-flash → 2.5-flash-lite → 2.0-flash`.
- OAuth-login gemini-cli gets 1,000 req/day but needs interactive login — NOT
  viable in CI. API-key lane is the only option; model choice is the lever.
- Groq (OpenAI-compatible, llama-3.3-70b 1,000 RPD, no credit card) is the
  documented alternative if Gemini free tiers ever collapse — requires a
  different CLI wrapper, not implemented.

## The quota preflight probe

`scripts/gemini_quota_probe.py` — 1-token generateContent per candidate model:

- workflow runs it BEFORE the agent loop; if all models are quota-dead the job
  skips silently — no burned runner minutes, no noise comments on PRs
- the probed live model is tried first in the fallback chain
- exit 0 = a model is live (prints which), 3 = all dead, 2 = no key

Run it locally to check state:
`GEMINI_API_KEY=... python3 scripts/gemini_quota_probe.py --all`

## Noise control

The PR-comment step is conditional on `steps.quota.outputs.live == 'true'` —
when everything is exhausted the lane dies silently instead of pasting quota
traces onto PRs (the 2026-12-10 spam incident on #3414).

## Extending

- New Gemini model: add to MODELS in the probe + the workflow's for-loop.
- New provider (Groq/OpenAI-compat): the probe pattern generalizes — one
  cheap ping per provider, skip when all dead. Keep the cost rule: free tiers
  only, never add a paid key.
