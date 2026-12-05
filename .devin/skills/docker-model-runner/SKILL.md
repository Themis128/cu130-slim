---
name: docker-model-runner
description: >-
  Local-first LLM inference via Docker Model Runner (DMR) — the primary text/NLP provider for the stack with OpenAI/Anthropic/Ollama-compatible APIs, model loading/warm-up, VRAM pressure healing, and Cloudflare fallback. Use for DMR health, model management, or generate-content issues.
---

# Docker Model Runner (DMR)

Local-first LLM inference via Docker Model Runner. DMR runs AI models locally
using Docker CLI commands and provides OpenAI, Anthropic, and Ollama-compatible
APIs for easy app integration. It is the **primary text inference provider** for
the Cloudless SocialAuto stack, with Cloudflare Workers AI as the only cloud
fallback.

## Architecture

> **2026-10-08 — THE WHOLE FLEET RUNS CPU (`--n-gpu-layers 0`).** DMR's
> llama.cpp backend hardcodes `-ngl 999` in `NewDefaultLlamaCppConfig`
> (docker/model-runner source) which disables llama.cpp's `--fit`
> auto-spill — so every model load raced the Windows desktop for the
> shared 8GB card and produced an all-day 502/timeout storm. CPU is
> slower but deterministic (4B ~15-55 tok/s, a generate-content round
> ≈5min). Do NOT re-add `--n-gpu-layers 99` thinking it speeds things
> up — it reintroduces the VRAM race. Revisit only if the GPU becomes
> dedicated (second card, or media jobs moved off the box).

```
┌─────────────────────────────────────────────────────────────┐
│  Host (RTX 3070 8GB VRAM — shared with Windows desktop)    │
│                                                             │
│  Docker Model Runner (port 12435)                          │
│  ├── llama.cpp engine (default, GGUF quantized)            │
│  │   └── ALL MODELS CPU-PINNED (n-gpu-layers 0)            │
│  │   ├── ai/qwen3:8b-q4_K_M   (long-form + schema)         │
│  │   ├── Qwen3-4B-Instruct    (short-form + chatbots)      │
│  │   ├── ai/qwen3-vl          (vision)                    │
│  │   ├── ai/llama3.2          (carousel copy + NLP)        │
│  │   ├── Qwen3-Embedding-0.6B (embeddings, hf.co)         │
│  │   └── ai/smollm3           (tiny/fast, ctx 4096)        │
│  └── Diffusers engine (NOT AVAILABLE on WSL2/Docker Desktop)│
│      └── ai/stable-diffusion (SDXL, 6.94GB DDUF, pulled)   │
│      └── Requires native Linux x86_64 + NVIDIA CUDA        │
│                                                             │
│  Local Diffusers container (separate, port 7860)           │
│  └── stable-diffusion-v1-5/stable-diffusion-v1-5           │
│      (primary image gen, ~2GB VRAM, fp16, WORKS on WSL2)   │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Containers (social-api, workers)                           │
│  DMR_URL = http://host.docker.internal:12435/engines/llama.cpp/v1 │
│  LOCAL_DIFFUSERS_URL = http://local-diffusers:7860         │
└─────────────────────────────────────────────────────────────┘
```

## API endpoints

### Base URLs

| Access from | URL |
|-------------|-----|
| Host | `http://localhost:12435` |
| Containers (Docker Desktop) | `http://model-runner.docker.internal` |
| Containers (Docker Engine) | `http://host.docker.internal:12435` or `http://172.17.0.1:12435` |

> **WSL2 note**: On Docker Desktop/WSL2, the TCP port 12435 may not be
> reachable from the host — verified 2026-11-12: `localhost`, the WSL
> gateway and the resolv.conf nameserver all refuse; only containers reach
> it via `host.docker.internal`. `_common.py` therefore falls back to a
> `docker exec` HTTP call inside `social-api` (override with
> `DMR_CONTAINER`/`DMR_CONTAINER_BASE`) when the direct request fails, so
> all scripts below work from WSL unchanged.

### OpenAI-compatible (primary)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/engines/v1/models` | GET | List loaded models |
| `/engines/v1/models/{namespace}/{name}` | GET | Retrieve model details |
| `/engines/v1/chat/completions` | POST | Chat completion |
| `/engines/v1/completions` | POST | Text completion |
| `/engines/v1/embeddings` | POST | Generate embeddings |

Supported parameters: `model`, `messages`, `prompt`, `max_tokens`,
`temperature`, `top_p`, `stream`, `stop`, `presence_penalty`,
`frequency_penalty`, `response_format` (JSON mode), `logprobs`.

> You can optionally include the engine name in the path:
> `/engines/llama.cpp/v1/chat/completions`

### Anthropic-compatible

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/anthropic/v1/messages` | POST | Create message |
| `/anthropic/v1/messages/count_tokens` | POST | Count tokens |

Supported parameters: `model`, `messages`, `max_tokens`, `temperature`,
`top_p`, `top_k`, `stream`, `stop_sequences`, `system`.

### Ollama-compatible

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/tags` | GET | List models |
| `/api/show` | POST | Show model info |
| `/api/chat` | POST | Chat |
| `/api/generate` | POST | Generate completion |
| `/api/embeddings` | POST | Embeddings |

### Image generation (Diffusers)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/engines/diffusers/v1/images/generations` | POST | Generate image |

> **WSL2/Docker Desktop limitation**: Diffusers engine is **not available**.
> Use the `local-diffusers` container (SD 1.5) at
> `http://local-diffusers:7860/v1/images/generations` instead.

### DMR native (model management)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/models/create` | POST | Pull/create a model |
| `/models` | GET | List local models |
| `/models/{namespace}/{name}` | GET | Get model details |
| `/models/{namespace}/{name}` | DELETE | Delete a local model |
| `/models/{name}/tag` | POST | Tag a model |
| `/models/{name}/push` | POST | Push model to registry |

### Management & monitoring

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/ps` | GET | List running (loaded) models — **verified working** |
| `/api/tags` | GET | List available models (Ollama-style) |
| `/api/chat` | POST | Chat; `keep_alive: 0` in the body evicts the model right after serving |
| `/models` | GET | Native model list |
| `/inference/status`, `/inference/ps`, `/inference/df`, `/inference/unload`, `/inference/_configure` | — | **404 on the current runner build** (`docker/model-runner:latest-vllm-cuda`, Desktop 4.91; verified 2026-09-26) — use the Ollama-API equivalents above, or `docker model` CLI from the host |

## CLI commands

```bash
# List pulled models
docker model list

# Pull a new model
docker model pull ai/qwen3:8b-q4_K_M

# Search for models (Docker Hub + HuggingFace)
docker model search llama
docker model search --json --source huggingface qwen
docker model search --source all --limit 50

# Inspect a model
docker model inspect ai/qwen3:8b-q4_K_M
docker model inspect --remote ai/llama3.2  # without pulling

# Show model info (human-readable)
docker model show ai/qwen3:8b-q4_K_M

# Configure context size (default 4096 for llama.cpp)
docker model configure --context-size 8192 ai/qwen3:8b-q4_K_M

# Set runtime flags (llama.cpp params)
docker model configure ai/qwen3:8b-q4_K_M -- --temp 0.7 --top-p 0.9

# Run a model interactively
docker model run ai/qwen3:8b-q4_K_M

# Benchmark a model (tokens/sec at different concurrency)
docker model bench ai/qwen3:8b-q4_K_M
docker model bench --json --concurrency 1,2,4 --duration 60s ai/qwen3:8b-q4_K_M

# List running (loaded) models
docker model ps

# Show disk usage
docker model df

# Unload models from memory
docker model unload --all
docker model unload ai/qwen3:8b-q4_K_M
docker model unload --backend llama.cpp

# Fetch logs
docker model logs
docker model logs --no-engines
docker model logs -f  # follow

# Tag a model
docker model tag ai/smollm2 myorg/smollm2:latest

# Push a model to registry
docker model push myorg/mymodel:latest

# Remove a model
docker model rm ai/old-model
docker model rm -f ai/old-model  # force

# Remove ALL models
docker model purge
docker model purge -f  # force

# Fetch request/response logs
docker model requests
docker model requests -f  # follow
docker model requests --model ai/smollm2

# Show DMR version
docker model version

# Check if DMR is running
docker model status
```

## Current models

| Model | Role | VRAM | Runtime config |
|-------|------|------|----------------|
| `ai/qwen3:8b-q4_K_M` | `DMR_TEXT_MODEL` — long-form (LinkedIn/Facebook) + schema/JSON | ~5.1GB | ctx 6144, keep-alive 5m |
| `hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M` | `DMR_MID_MODEL` + `DMR_CHATBOT_MODEL` — short-form platforms + all chatbots (non-thinking, ~90 TPS) | ~2.7GB | ctx 4096, keep-alive 30m |
| `ai/qwen3-vl` | `DMR_VISION_MODEL` — alt text, smart crop, tagging | ~5GB | on-demand only |
| `hf.co/Qwen/Qwen3-Embedding-0.6B-GGUF` | `DMR_EMBEDDING_MODEL` — Chroma vectors (1024 dims) | ~0.7GB | on-demand |
| `ai/smollm3` | `DMR_TINY_MODEL` — <200-char prompts | ~1.9GB | ctx 4096, keep-alive 5m, `--reasoning-budget 0` |
| `ai/smollm2` | Superseded rollback (360M) | 256MB | - |
| `ai/llama3.2` | Spare / manual selection | ~2GB | - |

## Platform-aware routing

`app/services/dmr.py::_select_model_by_complexity(prompt, schema,
model_override, platform)` picks the model per request. `platform` flows from
`call_inference(..., platform=)` → `call_dmr_chat`; generation endpoints pass
`request.platform`, chatbots pin `model_override=DMR_CHATBOT_MODEL`.

| Request shape | Model |
|---|---|
| `model_override` set | override wins |
| short-form platform (instagram, tiktok, x, threads, youtube, pinterest) — with or without schema | `DMR_MID_MODEL` (4B — `json_object` decode guarantees valid JSON) |
| long-form platform (linkedin, facebook, blog) or schema without platform | `DMR_TEXT_MODEL` (8B thinking) |
| prompt <200 chars, no platform | `DMR_TINY_MODEL` (smollm3) |
| everything else | `DMR_TEXT_MODEL` (8B) |

## Configuration

### Context size

```bash
# Set context to 8192 tokens (more memory, longer conversations)
docker model configure --context-size 8192 ai/qwen3:8b-q4_K_M

# Reset to default
docker model configure --context-size -1 ai/qwen3:8b-q4_K_M
```

| Context | Use case | Memory impact |
|---------|----------|---------------|
| 2,048 | Simple queries, short code | Low |
| 4,096 | Standard conversations (default) | Moderate |
| 8,192 | Long conversations, larger files | Higher |
| 16,384+ | Extended documents, multi-file | High |

### Runtime flags (llama.cpp)

```bash
# Deterministic (code generation)
docker model configure ai/qwen3:8b-q4_K_M -- --temp 0 --top-k 1

# Creative (storytelling)
docker model configure ai/qwen3:8b-q4_K_M -- --temp 1.2 --top-p 0.95

# Partial GPU offload (limited VRAM)
docker model configure ai/qwen3:8b-q4_K_M -- --n-gpu-layers 20

# Multi-core optimization
docker model configure ai/qwen3:8b-q4_K_M -- --threads 8 --batch-size 1024
```

### Compose integration

```yaml
models:
  llm:
    model: ai/qwen3:8b-q4_K_M
    context_size: 8192
    runtime_flags:
      - "--temp"
      - "0.7"
      - "--top-p"
      - "0.9"
```

### Config is ephemeral — watchdog reapplies it

`docker model configure` settings live **in runner memory only** — they are
wiped on EVERY `docker restart docker-model-runner`, Docker Desktop reset, or
WSL shutdown (verified: `configure show` returns `[]` after restart). They are
NOT in the models volume.

The `dmr-watchdog` compose service closes this gap: it polls the runner's
`StartedAt` every **10s** — on change it queues the canonical configs and
applies **one model per tick** via `POST /engines/_configure`, staggering
the background preloads each configure triggers (a burst of N configs = N
simultaneous cold loads = the RAM stampede this design avoids). A failed
push stays at the head of the queue and retries next tick. Canonical set
lives in `MODEL_CONFIGS` in docker-compose.yml — update it there, not by
hand:

```bash
docker-model configure --context-size 6144 --keep-alive 5m ai/qwen3:8b-q4_K_M
docker-model configure --context-size 4096 --keep-alive 30m hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M
docker-model configure --context-size 4096 --keep-alive 5m ai/smollm3 -- --reasoning-budget 0
```

Manual reapply: `scripts/dmr-configure.py`. Verify: `scripts/dmr-configure.py show`.

> **Gotcha**: `configure` REPLACES the whole per-model config — pass every
> flag in one call. And hf.co GGUFs (like the 4B) NEED explicit
> `--context-size` — their native ctx (262144) → llama.cpp tries to allocate
> a 36GB KV cache → OOM on load.

## Fleet pressure diagnostic (2026-11-13 failure class)

`scripts/dmr_pressure.py` — one-shot verdict for the RAM/lock failure
class that stalled the publish queue: models CPU-pinned (`n-gpu-layers
0`) means weights live in **system RAM**, not VRAM — when Windows free
RAM drops under ~4GB, `docker model ps` shows models stuck in
`Loading...` forever, `/api/ps` still lists them (`expires_at=0001`),
every chat call queues on `gpu:dmr_lock`, callers eat the 480s acquire
timeout, and Celery tasks die at their ~900s soft limit mid-gate.

```bash
scripts/dmr_pressure.py          # verdict + findings + hints
scripts/dmr_pressure.py --json   # machine-readable
```

Checks: stuck-Loading models, resident set, Windows free RAM
(powershell interop), `gpu:dmr_lock`/`gpu:media_busy` in Redis, and a
timed smollm3 chat probe. Remediation it prints: `docker model
restart-runner` (clears wedged loads), `dmr-unload.py --all`, Redis
`DEL gpu:dmr_lock` if the holder is wedged (TTL self-heals at 660s),
and the durable `wsl --shutdown` + Docker Desktop restart for
vsock/memory-pressure flapping. Verified live 2026-11-13: correctly
flagged 5 wedged loads while `/api/ps` looked healthy.

**Unload-requeue loop (verified 2026-11-16)**: `docker model ps`
`Loading...` rows are *pending load requests*, not resident models —
`unload` frees the loaded bytes but the queued callers re-request all
their models immediately, so a task backlog re-fills the loader queue
within seconds. Freeing VRAM helps only the NEXT request; the durable
lever is fewer distinct models in the request mix (the ~5-model fleet
can't coexist in 8GB). Also: `gpu_arbiter` serialization only works
when the caller's `REDIS_URL` is current — a container launched with a
pre-rotation `.env` logs `Redis unreachable (AuthenticationError) —
DMR unserialized` and every call bypasses the lock.

## VRAM management

**All models now run CPU (`n-gpu-layers 0`) — see the banner at the top.
The table below documents pre-CPU-pin GPU footprints for reference only.**

The RTX 3070 has 8GB VRAM, shared with the Windows desktop (browsers,
Widgets, Docker Desktop GUI routinely hold 2-8GB). DMR models auto-load
on request and unload when idle.

| Model | VRAM when loaded |
|-------|-----------------|
| qwen3:8b-q4_K_M (ctx 6144) | ~5.1GB |
| Qwen3-4B-Instruct (ctx 4096) | ~2.7GB |
| qwen3-vl | ~5GB |
| Qwen3-Embedding-0.6B | ~0.7GB |
| smollm3 | ~1.9GB |
| smollm2 (rollback) | ~256MB |
| stable-diffusion (SDXL) | ~6GB (cannot run on WSL2) |
| Local Diffusers SD 1.5 | ~2GB (works on WSL2) |

**Measured worst case**: 4B pinned (2.7GB) + 8B resident (5.1GB) ≈ **7.8GB**
of 8GB — they fit together, so keep-alive never causes OOM. Vision (~5GB) or
embeddings (~1GB) loading evicts the unpinned 8B (keep-alive 5m); the 4B
stays resident for chatbots.

**Important**: DMR models share GPU with the local-diffusers container.
Before an SD 1.5 generation run, unload DMR models
(`docker model unload --all`) if VRAM is tight.

## Inference engines

| Engine | Best for | Model format | GPU | WSL2? |
|--------|----------|--------------|-----|-------|
| llama.cpp | Local dev, resource efficiency | GGUF (quantized) | All platforms | Yes |
| vLLM | Production, high throughput | Safetensors | NVIDIA (Linux/WSL2) | Yes (Docker Desktop 4.54+) |
| Diffusers | Image generation (Stable Diffusion) | DDUF | NVIDIA (Linux only) | **No** |

### vLLM operational notes (verified Sept 2026)

- **Configure with the FULL model ref**: `docker model configure
  docker.io/ai/smollm2-vllm:latest --gpu-memory-utilization 0.25`. The short
  name (`ai/smollm2-vllm`) exits 0 but silently no-ops — verify with
  `docker model configure show <model>`.
- **Once a model has a runtime config, the API resolves ONLY the full ref**:
  `ai/smollm2-vllm` → 404, `docker.io/ai/smollm2-vllm:latest` → 200. The
  app's `dmr-vllm` provider defaults to the full ref for this reason.
- **VRAM contention**: vLLM defaults to `gpu-memory-utilization 0.92` and
  fails with `Free memory ... is less than desired GPU memory utilization`
  when llama.cpp models hold VRAM. 0.25 (~2GB) works for smollm2-vllm
  alongside llama.cpp; unload GGUF models (`docker model unload --all`)
  before loading larger vLLM models.
- Runner-level config (e.g. `docker model configure --gpu-memory-utilization`
  on the runner) is lost when `install-runner`/`reinstall-runner` recreates
  the `docker-model-runner` container — reapply per-model configs after.

## Fallback chain

```
Text:  DMR (local) → Cloudflare Workers AI (cloud, ONLY fallback)
Image: Local Diffusers (local GPU) → Cloudflare Workers AI (cloud, ONLY fallback)
```

Other cloud providers (Groq, Gemini, Mistral, Cohere, OpenRouter, NVIDIA,
HuggingFace, OpenAI, SambaNova) are in PROVIDER_CATALOG for manual selection
but NOT in the automatic fallback chain.

## Security

- DMR API is **not authenticated** — any client that can reach it can use it
- On Linux, DMR runs inside a container (isolation boundary)
- On macOS/Windows, engines run in a sandboxed environment
- No prompt content or responses are collected (privacy-preserving)

## MCP server

The DMR MCP server (`scripts/dmr-mcp-server.py`) exposes **26 tools** to AI
agents via JSON-RPC over stdio. It automatically falls back to `docker model`
CLI commands when the HTTP API is unreachable (common on WSL2).

### Tool categories

**Model management** (9 tools):
- `dmr_status` — Check DMR health, backend status, loaded models
- `dmr_list` — List all local (pulled) models
- `dmr_pull` — Pull a model from Docker Hub or HuggingFace
- `dmr_inspect` — Inspect a model's details (local or remote)
- `dmr_rm` — Remove one or more local models
- `dmr_tag` — Tag a local model with a new name
- `dmr_push` — Push a model to a registry
- `dmr_search` — Search for models on Docker Hub and HuggingFace
- `dmr_purge` — Remove ALL local models

**Inference** (7 tools):
- `dmr_chat` — OpenAI-compatible chat completion (JSON mode, tool calling)
- `dmr_completion` — OpenAI-compatible text completion
- `dmr_embed` — Generate embeddings
- `dmr_vision` — Multimodal vision (image + text prompt)
- `dmr_ollama_chat` — Ollama-compatible chat
- `dmr_anthropic` — Anthropic-compatible messages
- `dmr_generate_image` — Diffusers image generation

**Monitoring & management** (10 tools):
- `dmr_ps` — List running (loaded in memory) models
- `dmr_df` — Show disk usage
- `dmr_unload` — Unload models from memory
- `dmr_bench` — Benchmark model performance (TPS)
- `dmr_logs` — Fetch DMR logs
- `dmr_configure` — Set model runtime config (context-size, keep-alive, thinking, flags)
- `dmr_configure_show` — Show current runtime configs (remember: wiped on restart)
- `dmr_vram` — GPU name, VRAM used/free/total, utilization, power
- `dmr_validate` — Check all SocialAuto-expected models are present
- `dmr_route` — Preview platform-aware model routing (mirrors `_select_model_by_complexity`)

### MCP config

```json
{
  "mcpServers": {
    "dmr": {
      "command": "python3",
      "args": ["/home/tbaltzakis/cu130-slim/.devin/skills/docker-model-runner/scripts/dmr-mcp-server.py"]
    }
  }
}
```

Environment variables:
- `DMR_BASE` — Base URL (default: `http://localhost:12435`)
- `DMR_TIMEOUT` — Request timeout in seconds (default: 120)

## Docker Desktop context gotcha (verified 2026-12-04)

The auto-detected `docker model` context can use the internal management
listener `localhost:12434`; after Desktop upgrades that listener may be
IPv6-refused (`dial tcp [::1]:12434`) while the TCP endpoint at
`127.0.0.1:12435` is healthy and `/engines/v1/models` still serves. Symptom:
`docker model ls` is empty or pulls die mid-download. Fix the CLI context,
not the model list:

```powershell
docker.exe model context create dmr-12435 http://127.0.0.1:12435   # if absent
docker.exe model context use dmr-12435
docker.exe model pull hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M
```

WSL cannot usually reach `127.0.0.1:12435`; run management pulls through
`docker.exe` on Windows and use the container fallback for inference probes.

## Scripts

| Script | Description |
|--------|-------------|
| `scripts/dmr-status.py` | Check DMR status, loaded models, VRAM usage |
| `scripts/dmr-chat.py` | Quick chat with a DMR model (OpenAI API) |
| `scripts/dmr-completion.py` | Text completion (OpenAI /v1/completions) |
| `scripts/dmr-embed.py` | Generate embeddings |
| `scripts/dmr-vision.py` | Vision request (image + text prompt) |
| `scripts/dmr-ollama.py` | Ollama-compatible chat |
| `scripts/dmr-anthropic.py` | Anthropic-compatible messages |
| `scripts/dmr-pull.py` | Pull a new model |
| `scripts/dmr-list.py` | List all local models with details |
| `scripts/dmr-search.py` | Search for models on Docker Hub and HuggingFace |
| `scripts/dmr-ps.py` | List running (loaded) models |
| `scripts/dmr-df.py` | Show disk usage |
| `scripts/dmr-unload.py` | Unload models from memory |
| `scripts/dmr-bench.py` | Benchmark a model's performance |
| `scripts/dmr-logs.py` | Fetch DMR logs |
| `scripts/dmr-rm.py` | Remove a local model |
| `scripts/dmr-tag.py` | Tag a model |
| `scripts/dmr-push.py` | Push a model to a registry |
| `scripts/dmr-configure.py` | Apply canonical runtime configs (also `show`) — re-run after any runner restart |
| `scripts/dmr-vram.py` | GPU VRAM, utilization, power + budget guide |
| `scripts/dmr-route.py` | Preview platform-aware routing without sending a request |
| `scripts/dmr-validate.py` | Check all expected models are pulled |
| `scripts/dmr-env-check.py` | Reconcile `.env` `DMR_*_MODEL` refs vs `/engines/v1/models` — classifies OK / PULLABLE / CUSTOM, `--pull` pulls missing refs sequentially (concurrent pulls hit Windows blob file-locks), `--probe` runs a minimal inference call per model |
| `scripts/dmr_env_drift.py` | Detect DMR env/model drift across `.env`, container env, and pulled models — run after any DMR alert or .env/compose edit |
| `scripts/dmr-warmup.py` | Warm the 4B + 8B hot-path models |
| `scripts/dmr_pressure.py` | Fleet pressure verdict — wedged loads, low host RAM, dmr_lock contention, chat-probe canary |
| `scripts/dmr-restore.sh` | Runner-container-GONE recovery — image pull (EOF retry), `install-runner` with `_MODEL_RUNNER_TREAT_DESKTOP_AS_MOBY=1`, API wait + verify. `--check` reports state only |

## Common operations

### Check DMR health

```bash
curl -sf http://localhost:12435/engines/v1/models | python3 -m json.tool
# OR
docker model status
```

### Quick chat test

```bash
curl -s http://localhost:12435/engines/llama.cpp/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"ai/smollm2","messages":[{"role":"user","content":"Hello!"}]}' | jq -r '.choices[0].message.content'
```

### Vision (multimodal)

```bash
curl -s http://localhost:12435/engines/llama.cpp/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "ai/qwen3-vl",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "What is in this image?"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
    ]}]
  }' | jq -r '.choices[0].message.content'
```

### Generate embeddings

```bash
curl -s http://localhost:12435/engines/llama.cpp/v1/embeddings \
  -H "Content-Type: application/json" \
  -d '{"model":"hf.co/Qwen/Qwen3-Embedding-0.6B-GGUF","input":"test text"}' | jq '.data[0].embedding[:5]'
```

### Pull a new model from Docker Hub

```bash
docker model pull ai/llama3.2
```

### Pull from Hugging Face

```bash
docker model pull hf.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF
```

### Search for models

```bash
docker model search --json llama
docker model search --json --source huggingface qwen --limit 10
```

### Benchmark a model

```bash
docker model bench --json ai/qwen3:8b-q4_K_M
```

### Free VRAM by unloading models

```bash
docker model unload --all
docker model unload ai/qwen3:8b-q4_K_M
```

## References

- [DMR REST API reference](https://docs.docker.com/ai/model-runner/api-reference/)
- [Docker Model Runner docs](https://docs.docker.com/ai/model-runner)
- [GitHub: docker/model-runner](https://github.com/docker/model-runner)
- [DeepWiki: Model Management Endpoints](https://deepwiki.com/docker/model-runner/8.1-model-management-endpoints)
- [DeepWiki: Inference Endpoints](https://deepwiki.com/docker/model-runner/8.2-inference-endpoints)
- [DeepWiki: Management Endpoints](https://deepwiki.com/docker/model-runner/8.3-management-endpoints)


## VRAM wedge — queued "Loading..." loads (seen 2026-10-06)

Symptom: generate-content 502s; n8n nodes abort at their 300s timeout with
'connection aborted'; logs show 'DMR: insufficient VRAM — freeing GPU' +
'docker CLI not found — DMR CLI fallback unavailable'.

Diagnosis:
- Host nvidia-smi is BLIND to container VRAM under WSL2 — always check
  inside: docker exec docker-model-runner nvidia-smi
- docker model ps shows models stuck 'Loading...' — queued load requests
  that can't fit never time out and block the scheduler; /api/ps shows
  expires_at=0001-01-01 (epoch) for these queued entries, NOT a real pin
- Real caller chain: n8n -> social-api generate-content -> DMR; a 502
  means the model load queued behind doomed loads

Recovery:
1. POST /engines/unload {"all": true} on :12435 (evicts runners)
2. docker restart docker-model-runner (clears wedged queued loads)
3. keep-warm task re-establishes mid-4B + llama3.2 (~90s)
4. verify: docker model ps + a direct chat completion

Notes:
- _BEST_PRACTICE_CONFIGS keep_alives are all finite (2m/30m/90s/60s) —
  epoch-0 expiry in /api/ps means 'queued', not an admin pin
- Admin keep-alive overrides persist in Redis hash dmr:config_overrides
- ComfyUI /free is called by the heal path only when its queue is idle

## Runner container gone — full reinstall (seen 2026-10-08, again 2026-11-15)

Automated: `scripts/dmr-restore.sh` runs this whole procedure (`--check`
for state only). Manual steps below.

Symptom: `docker-model-runner` missing from `docker ps -a`, port 12435
refused everywhere, watchdog logs "container gone — Docker Desktop restart
required". Root cause: a `docker system prune` (DevOptimizer cache-cleaner /
dev-cleanup / wsl-deep-clean scheduled tasks) deleted the runner while it
was stopped. The `docker-model-runner-models` volume and the
`docker/model-runner:*` images survive prune (named volume + tagged
images), so no models are lost.

Recovery:
1. `docker desktop restart` from Windows PowerShell if the engine is
   otherwise healthy but forwards are wedged (`/forwards/expose 500`).
2. Reinstall:
   `_MODEL_RUNNER_TREAT_DESKTOP_AS_MOBY=1 docker model install-runner \
     --backend vllm --gpu cuda --port 12435`
   The env var is REQUIRED on this host: install-runner adds a second
   port-binding on the bridge gateway IP (172.17.0.1) so containers can
   reach the runner — Docker Desktop's `/forwards/expose` path wedges on
   that bind ("ports are not available ... unexpected status: 500" even
   though nothing listens). With the env var only 127.0.0.1:12435 is
   bound; containers still reach DMR via host.docker.internal:12435 ->
   Windows loopback -> localhostForwarding -> VM -> runner (verified).
   Direct 172.17.0.1:12435 access from containers does NOT work — the
   gateway bind is skipped.
3. dmr-watchdog reapplies the canonical per-model configs on the next
   tick (it keys off the runner's StartedAt) — no manual _configure needed.
4. If install still fails with forwards/expose 500: stale winnat
   reservation — `net stop winnat && net start winnat` in elevated
   PowerShell (or `wsl --shutdown`), then retry.

Prune protection (applied 2026-10-08): the three DevOptimizer prune call
sites now pass
`--filter "label!=com.docker.desktop.service=model-runner" --filter "label!=com.docker.model-runner.role=model-storage"`
so the runner container/image and the models volume survive `docker
system prune` even when stopped. Do NOT remove those filters, and never
run a bare `docker system prune` manually on this host.

## Cold-load timeouts (call_dmr_chat)

- Non-schema calls use a 30s per-attempt timeout — fine for resident
  models, but a cold GGUF->VRAM load takes 60-290s on this host.
- `_call_dmr_chat_internal` checks `/api/ps` residency: when the target
  model isn't loaded the timeout is stretched to `DMR_COLD_TIMEOUT`
  (env, default 240s). Resident calls keep the caller's timeout so a
  wedged runner still fails fast.
- Chatbot/short-form calls stay responsive because the keep-warm task
  keeps smollm3 + 4B resident; the 8B/vision models are expected cold —
  keep_alive 2m/90s means most LinkedIn/schema calls pay a load.
- `ConnectionError` messages include the exception repr — a bare
  "DMR failed after retry:" with nothing after the colon means an httpx
  timeout (empty str()).

## Env drift → gpu:dmr_lock churn (seen 2026-11-12)

Symptom: ops-agent alerts `gpu:dmr_lock held at N consecutive checks`;
`docker model ps` shows multiple models stuck `Loading...` for 10min+;
worker logs show `cold-load timeout` + `insufficient VRAM — freeing GPU`
in a loop.

Root cause was NOT a wedged lock holder — it was **config drift**:

- `.env` had every `DMR_*_MODEL` flattened to `smollm2` (256MB rollback
  model) + `DMR_EMBEDDING_MODEL=nomic-embed-text` — an emergency VRAM
  workaround never reverted after the fleet went CPU-pinned.
- `docker-compose.yml` `x-worker-env` injects `${DMR_X:-smollm2}`
  **defaults** — an EMPTY `.env` value falls through to the compose
  default, so "clear the override" silently re-applies smollm2.
  `.env` must carry EXPLICIT canonical refs for every DMR_*_MODEL.
- `DMR_MEDIA_MODEL` compose default `cloudless/qwen3-4b-media:latest`
  was never pulled on this host → every media-prompt call failed.
- Result: callers requested missing/wrong models → cold-load timeouts
  → cancel/retry stampede → `gpu:dmr_lock` (660s TTL, single-flight)
  stayed continuously held by the churn → looked "wedged" but was
  actually saturated.

Detection: `scripts/dmr_env_drift.py [--fix]` — compares `.env`,
container env (`docker exec social-api env`), and `docker model list`
against the canonical fleet, plus flags stuck `Loading...` entries.

Remediation order: fix `.env` explicit values → `docker model pull`
missing models → `docker compose up -d` the 6 app services (env_file
vars are baked at container CREATE — `restart` does NOT reload them)
→ verify `dmr_env_drift.py` clean + `check_dmr_health` missing_models=[].
