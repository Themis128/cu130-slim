# DMR RAM-pressure knobs (web research 2026-12-12)

Researched after the morning quality-gate deferral cluster. Docker Model Runner
memory management surface relevant to this RAM-starved host:

## The knobs

- `docker model unload [--all|MODEL]` / API `POST /inference/unload`
  body `{all, backend, models[]}` — manual eviction, frees RAM immediately.
  NOTE: from WSL the docker CLI hits :12435 (often refused); use the
  dmr-lan-proxy at `localhost:12436` HTTP directly. `/engines/ps` lists
  loaded runners with keep_alive + last_used.
- Per-model keep-alive: `POST /inference/_configure` `{model, keep_alive}`
  — "5m" default, "0" = unload immediately after request, "-1" = never.
  Setting keep_alive low on big models limits overlap pressure.
- Context size: `docker model configure --context-size 4096 <model>` —
  each 1000 tokens of context costs ~100-500MB RAM. llama.cpp default 4096.
- Loader eviction is imperfect: docker/model-runner issue #1014 — DMR does
  NOT always auto-unload idle models when a new one needs memory
  (cudaMalloc/alloc failure at load). Manual unload before big loads is the
  workaround.
- DMR holds in-flight requests until resources free instead of returning 503
  (by design) — this is WHY a wedged load hangs the publish gate instead of
  erroring fast. Fail-open must happen caller-side (external-call-budget).

## Estate sizing facts (verified live 2026-12-12)

- qwen3:8b-q4_K_M needs ~5.2GB — too big for this host under pressure;
  nothing in the publish path uses it (messaging API request-param defaults
  only — latent).
- hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M (2.3GB) is the configured
  model for ALL DMR_*_MODEL env vars — correct sizing; served 1.1s from
  inside social-api even post-flap.
- llama3.2 (1.87GB) + smollm3 (1.78GB) also pulled as lighter lanes.
