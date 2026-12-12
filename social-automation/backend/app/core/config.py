import logging
from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# httpx logs every request URL at INFO; Graph API calls carry access_token
# in query params, which would leak tokens into worker/container logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Compute env file path: /app/.env (mounted from host)
ENV_FILE_PATH = "/app/.env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE_PATH,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App
    APP_NAME: str = "Social Automation API"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    # Expose Swagger/ReDoc UI independently of DEBUG mode.
    EXPOSE_API_DOCS: bool = True
    # Set to "test" or "development" to disable the rate-limiter per-request key.
    APP_ENV: str = "production"
    API_PREFIX: str = "/api/v1"
    # Display / scheduling timezone (Greece). DB timestamps remain UTC.
    APP_TIMEZONE: str = "Europe/Athens"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres_password@social-postgres:5432/social"

    # JWT
    JWT_SECRET_KEY: str = "change-me-in-production"
    JWT_ALGORITHM: str = "HS256"

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def validate_jwt_secret(cls, v: str) -> str:
        if len(v) < 32 or v == "change-me-in-production":
            raise ValueError(
                "JWT_SECRET_KEY must be at least 32 characters and cannot be the default value. "
                'Set it in .env: JWT_SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")'
            )
        return v

    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Encryption for OAuth tokens
    ENCRYPTION_KEY: str = "change-me-32-chars-minimum!!"

    # n8n
    N8N_API_URL: str = "http://n8n:5678"
    N8N_API_KEY: str = ""
    N8N_USER: str = ""
    N8N_PASSWORD: str = ""

    # ComfyUI
    COMFYUI_URL: str = "http://comfyui:8000"

    # ChromaDB
    CHROMA_URL: str = "http://chromadb:8000"

    # Docker Model Runner — GPU runner on the host (OpenAI-compatible API)
    # Reachable from containers via host.docker.internal:12435 (llama.cpp CUDA,
    # -ngl 999 full offload). The legacy Docker Desktop CPU runner stays on
    # 12434 as a spare but is not used by the app.
    # Models are pulled via `docker model pull ai/<name>` and loaded on demand.
    DMR_URL: str = "http://host.docker.internal:12435/engines/llama.cpp/v1"
    # Base URL (no /engines/... suffix) for sidecars and worker tasks.
    DMR_BASE_URL: str = "http://host.docker.internal:12435"
    # ai_functions transport aliases (ollama-compatible OpenAI endpoints).
    DMR_EMBED_URL: str = ""
    DMR_MODEL: str = ""
    DMR_QUALITY_MODEL: str = ""
    DMR_EMBED_MODEL: str = ""
    DMR_TEXT_MODEL: str = "ai/qwen3:8b-q4_K_M"  # long-form + schema/JSON (thinking model, ~5.2GB)
    DMR_VISION_MODEL: str = "ai/qwen3-vl"
    DMR_EMBEDDING_MODEL: str = "hf.co/Qwen/Qwen3-Embedding-0.6B-GGUF"
    DMR_TINY_MODEL: str = "ai/smollm3"
    # Mid-tier non-thinking instruct (4B, ~2.7GB resident) — short-form platform
    # copy + chatbots. Pinned via keep-alive so the latency-critical paths stay warm.
    DMR_MID_MODEL: str = "hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M"
    # Media-prompt model — LoRA-tuned Qwen3-4B for realistic visual prompts
    # (.devin/skills/dmr-finetune). Empty → falls back to DMR_MID_MODEL.
    DMR_MEDIA_MODEL: str = ""
    # Chatbot model — needs strong instruction-following (pricing/recruiting/disclosure rules)
    DMR_CHATBOT_MODEL: str = "hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M"
    # Fleet-brain — LLM policy layer over the stack-ops control plane
    # (app/worker/tasks/fleet_brain.py). Modes: off | advise (default — journal
    # only) | act (apply whitelisted wake/sleep/keepawake via stack-ops API).
    FLEET_BRAIN_MODE: str = "advise"
    FLEET_BRAIN_MODEL: str = ""  # optional DMR model override for policy calls
    FLEET_BRAIN_MAX_ACTIONS: int = 3
    FLEET_BRAIN_COOLDOWN_S: int = 1800  # min seconds between applied actions per service
    FLEET_BRAIN_KEEPAWAKE_MAX_TTL: int = 7200
    STACK_OPS_URL: str = "http://stack-ops:8787"
    # Experimental vLLM backend on the same GPU runner (safetensors models only).
    DMR_VLLM_URL: str = "http://host.docker.internal:12435/engines/vllm/v1"
    # Max concurrent DMR requests — protects the 8GB card from KV-cache contention.
    DMR_MAX_CONCURRENCY: int = 4
    DMR_COLD_TIMEOUT: float = 240.0  # per-request timeout when target model isn't resident

    # LanguageTool self-hosted spell/grammar checker
    LANGUAGETOOL_URL: str = "http://languagetool:8010"
    # Comma-separated words LanguageTool must never "correct" (proper nouns
    # it mangles — Redis→Regis, Kakkava→Baklava). Extend via env, don't
    # shrink the defaults.
    LANGUAGETOOL_PROTECTED_WORDS: str = (
        "Kakkava,Redis,cloudless,cloudless.gr,SocialAuto,Polar,n8n,noVNC,instagrapi,TikTok,LinkedIn,DevOps,FinOps,Airflow,asyncpg,Sofia"
    )
    # LanguageTool rule categories auto_correct must NOT apply — these rewrite
    # intended voice rather than fix errors (STYLE rewrites short punchy
    # sentences; TYPOGRAPHY injects curly quotes/em-dashes that Sofia scoring
    # penalizes; REDUNDANCY strips deliberate emphasis; WIKIPEDIA/AI_HB rules
    # are premium hints). Comma-separated category IDs.
    LANGUAGETOOL_SKIP_CATEGORIES: str = "STYLE,TYPOGRAPHY,REDUNDANCY,WIKIPEDIA,COLLOQUIALISMS,CASUAL,CREATIVE_WRITING"
    # Rule-id prefixes auto_correct must NOT apply (LanguageTool's premium
    # AI-generated hints — noisy on short social copy).
    LANGUAGETOOL_SKIP_RULE_PREFIXES: str = "AI_HB_,PREMIUM_"

    # Publish quality gate — a post going live must score at or above this
    # composite SEO/NLP score after the auto-improvement loop runs. Posts
    # below the bar are skipped (never burned retries) and Slack-alerted for
    # manual fix + requeue. Set to 0 to disable the gate.
    PUBLISH_MIN_SEO_SCORE: int = 80
    # Improvement rounds the gate may run before accepting/rejecting.
    PUBLISH_QUALITY_MAX_ITERATIONS: int = 2
    # Wall-clock budget for one pre-publish quality-gate pass (spellcheck +
    # NLP fix + SEO improve loop). On timeout the queue item defers
    # PUBLISH_GATE_RETRY_DELAY_S seconds instead of dying locked. Raise this
    # when DMR is cold/contended; the gate itself is unchanged.
    PUBLISH_GATE_TIMEOUT_S: float = 300.0
    # Per-provider inference budget inside the publish gate. Kept short so a
    # wedged DMR attempt fails over to Cloudflare instead of consuming the
    # whole gate budget before the fallback chain can run. <=0 restores the
    # providers' historical defaults.
    PUBLISH_GATE_INFERENCE_TIMEOUT_S: float = 25.0
    PUBLISH_GATE_RETRY_DELAY_S: int = 900
    # Fresh-rewrite retry: when the gate's own improve loop still misses the
    # bar, generate ONE brand-new version of the copy, defer the target
    # PUBLISH_GATE_REWRITE_DELAY_S seconds, and let the next sweep re-gate
    # the new content hash. Exhausted budget falls back to skip + alert.
    PUBLISH_GATE_REWRITE_MAX: int = 1
    PUBLISH_GATE_REWRITE_DELAY_S: int = 300

    # Publish media-semantics gate — before dispatch, each image asset is
    # captioned by the DMR vision model and judged against the post copy;
    # a mismatch skips the target (wrong-media posts like the 2026-11-06
    # LinkedIn "marketing slide for a pricing post" never ship again).
    # Fail-open when vision is unavailable. Set to false to disable.
    PUBLISH_MEDIA_SEMANTIC_QA: bool = True
    # Max image assets semantically checked per publish (first N in
    # media_ids order — the lead image carries the topic).
    PUBLISH_MEDIA_QA_MAX_IMAGES: int = 3
    # Hard per-image budget for the semantic check. The DMR vision chain
    # (GPU-idle wait → slot acquire → model load → inference → heal+retry)
    # can stall ~20min when the runner is wedged — that must never park a
    # publishing worker. Timeout degrades to "vision unavailable" fail-open.
    PUBLISH_MEDIA_QA_TIMEOUT_S: float = 90.0
    # Budget for the advisory SEO analysis in the carousel pipeline. The
    # underlying DMR call can stall behind model loads for tens of minutes;
    # SEO scoring must never park the pipeline.
    SEO_ANALYZE_TIMEOUT_S: float = 60.0
    # Same hazard for the carousel pipeline's advisory media-quality pass
    # (NLP + spellcheck + SEO through DMR).
    CAROUSEL_QUALITY_TIMEOUT_S: float = 120.0
    # Total wall-clock budget for ALL semantic checks in one publish. The
    # per-image timeout alone can exceed the per-item publish deadline
    # (120s on most platforms): N images × 90s >> deadline → the outer
    # asyncio.wait_for cancels publish_to_platform mid-QA and the item
    # dies as an unhandled TimeoutError (2026-11-24 telegram/threads/
    # twitter incident). 55s leaves ~65s of the 120s deadline for the
    # actual platform call; <=0 disables the total cap.
    PUBLISH_MEDIA_QA_TOTAL_BUDGET_S: float = 55.0
    # What to do when NO vision backend answers (DMR down and Cloudflare
    # fallback unavailable): "open" publishes anyway (deterministic checks
    # remain the floor), "closed" skips the publish until vision recovers.
    # Vision-down skips are never cached, so recovery unblocks queued posts.
    PUBLISH_MEDIA_QA_ON_VISION_DOWN: str = "open"

    # Self-hosted SearXNG metasearch (deployed on omv — see deploy/omv-workspace).
    # JSON API used by /api/v1/ai/web-search and web-grounded generate-content.
    SEARXNG_URL: str = "http://searxng:8080"

    # Local NVIDIA NIM for Stable Diffusion 3.5
    LOCAL_NIM_URL: str = "http://host.docker.internal:8000/v1/infer"

    # Local Diffusers text-to-image (SD 1.5, GPU container)
    LOCAL_DIFFUSERS_URL: str = "http://local-diffusers:7860"
    LOCAL_DIFFUSERS_MODEL: str = "stable-diffusion-v1-5/stable-diffusion-v1-5"

    # Image quality gate — images below MIN_IMAGE_QUALITY_SCORE are flagged in
    # meta_data with quality_failed=True. Images below MIN_IMAGE_SHARPNESS are
    # rejected outright (blurry/broken). Set to 0 to disable either gate.
    MIN_IMAGE_QUALITY_SCORE: int = 60
    MIN_IMAGE_SHARPNESS: int = 20

    # Cloud AI Provider API Keys
    GROQ_API_KEY: str = ""
    TOGETHER_API_KEY: str = ""
    PIXAZO_API_KEY: str = ""
    NVIDIA_API_KEY: str = ""
    HUGGINGFACE_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""
    SAMBANOVA_API_KEY: str = ""
    MISTRAL_API_KEY: str = ""
    COHERE_API_KEY: str = ""
    FAL_KEY: str = ""
    OPENAI_API_KEY: str = ""
    CLOUDFLARE_API_TOKEN: str = ""
    CLOUDFLARE_AI_API_TOKEN: str = ""
    CLOUDFLARE_WORKERS_AI_TOKEN: str = ""
    CLOUDFLARE_ACCOUNT_ID: str = ""

    @model_validator(mode="after")
    def _backfill_cf_token(self):
        """Backfill the CF token chain: a valid token provisioned under
        CLOUDFLARE_AI_API_TOKEN / CLOUDFLARE_WORKERS_AI_TOKEN must reach the
        many consumers of CLOUDFLARE_API_TOKEN (12+ surfaces) when the
        canonical name is empty. Never overrides an explicitly set value —
        this fixes the absent-token class, not dead-token rotation.
        (2026-11-28: messenger sidecar ran with zero CF env for weeks.)
        """
        if not (self.CLOUDFLARE_API_TOKEN or "").strip():
            for alt in (self.CLOUDFLARE_AI_API_TOKEN, self.CLOUDFLARE_WORKERS_AI_TOKEN):
                if (alt or "").strip():
                    self.CLOUDFLARE_API_TOKEN = alt.strip()
                    break
        return self

    # Cloudflare D1 (primary SQL databases)
    D1_SOCIAL_AUTOMATION_ID: str = ""
    D1_N8N_ID: str = ""
    D1_METABASE_ID: str = ""
    # Master switch. Set to false to run Postgres-only and avoid all D1 writes/charges.
    D1_ENABLED: bool = True

    # Cloudflare KV (cache + queue)
    KV_CACHE_NAMESPACE: str = ""
    KV_QUEUE_NAMESPACE: str = ""

    # Cloudflare Vectorize (embeddings)
    VECTORIZE_INDEX_NAME: str = "social-embeddings"

    # Redis (for Celery/queue)
    REDIS_URL: str = "redis://redis:6379/0"

    # Redis DB for Messenger bot state (cooldowns, pause, per-thread config)
    # Uses DB 1 to isolate from Celery/app state on DB 0
    MESSENGER_REDIS_URL: str = "redis://redis:6379/1"

    # CORS - stored as comma-separated string in env, parsed to list
    CORS_ORIGINS_STR: str = "http://localhost:8083,http://localhost:3000,http://localhost:3001,http://localhost:8082"

    @property
    def CORS_ORIGINS(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS_STR.split(",")]

    # Social OAuth
    LINKEDIN_NEWSLETTER_SERIES_URN: str = ""
    LINKEDIN_CLIENT_ID: str = ""
    LINKEDIN_CLIENT_SECRET: str = ""
    LINKEDIN_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/linkedin/callback"
    LINKEDIN_USERNAME: str = ""
    LINKEDIN_PASSWORD: str = ""
    # Sponsored ad account for paid/boost analytics (Advertising Reporting
    # API). Baltzakis Ad Account = 512642510.
    LINKEDIN_AD_ACCOUNT_ID: str = ""
    # Extra OAuth scopes appended to the LinkedIn connect flow. Only set
    # "r_ads_reporting" AFTER the Advertising Reporting API product is enabled
    # on the developer app — requesting an unapproved scope degrades the
    # consent screen.
    LINKEDIN_EXTRA_SCOPES: str = ""

    TWITTER_CLIENT_ID: str = ""
    TWITTER_CLIENT_SECRET: str = ""
    TWITTER_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/twitter/callback"

    # ── Authentik OIDC (SSO into SocialAuto itself) ──
    # Secret lives in .env (gitignored) / compose passthrough — never in source.
    AUTHENTIK_ISSUER: str = "https://auth.cloudless.gr/application/o"
    AUTHENTIK_CLIENT_ID: str = "social_client"
    AUTHENTIK_CLIENT_SECRET: str = ""  # empty = OIDC SSO disabled (warned at import)
    # Credentials for the browser-fallback login flow (x.com web UI). The
    # username must be the account handle — entering an email routes into
    # X's signup funnel ("Email signups are only allowed on the apps").
    TWITTER_LOGIN_USERNAME: str = ""
    TWITTER_LOGIN_EMAIL: str = ""
    TWITTER_LOGIN_PASSWORD: str = ""

    INSTAGRAM_CLIENT_ID: str = ""
    INSTAGRAM_CLIENT_SECRET: str = ""
    INSTAGRAM_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/instagram/callback"

    # Instagram Business Login (Instagram API with Instagram Login, graph.instagram.com)
    INSTAGRAM2_CLIENT_ID: str = ""
    INSTAGRAM2_CLIENT_SECRET: str = ""
    INSTAGRAM2_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/instagram2/callback"

    # Instagram Private API (aiograpi-rest Docker sidecar)
    # Used for profile writes (bio, picture, name, website, phone) that the
    # official Graph API does not support.  The sidecar runs on port 8000
    # inside the compose network, exposed as 8010 on the host.
    INSTAGRAM_PRIVATE_API_URL: str = "http://instagram-private-api:8000"
    INSTAGRAM_USERNAME: str = ""
    INSTAGRAM_PASSWORD: str = ""

    # Browser-CDP publish lane: run rupload/configure as fetch() inside the
    # authenticated instagram.com tab on the debug Chrome (keeps the browser
    # session intact — worker-side sessionid transplants get revoked by
    # Instagram within minutes). Empty disables the lane.
    INSTAGRAM_BROWSER_CDP_URL: str = ""

    # Residential/mobile proxy for Instagram private API — datacenter IPs
    # get challenge_required from Instagram's anti-abuse system.
    # Format: http://user:pass@host:port  or  socks5://user:pass@host:port
    # Default: Cloudflare WARP proxy (free, non-datacenter IP)
    INSTAGRAM_PROXY: str = "socks5://warp-proxy:1080"
    # Comma-separated list of fallback proxies for rotation on blocks/throttling.
    # Proxies are sticky per account; only rotate when a proxy is flagged.
    INSTAGRAM_PROXY_POOL: str = ""
    # Max Instagram requests per minute per account (0 = unlimited).
    INSTAGRAM_RATE_LIMIT_RPM: int = 30
    # HikerAPI key for a read-only Instagram fallback when local throttling occurs.
    HIKER_API_KEY: str = ""

    # Browser bridge (browser-novnc container) — used as fallback for
    # Instagram profile operations when the aiograpi-rest sidecar fails
    # (challenge_required, login_required, fingerprint mismatch).
    BROWSER_BRIDGE_URL: str = "http://browser-novnc:9223"

    FACEBOOK_CLIENT_ID: str = ""
    FACEBOOK_CLIENT_SECRET: str = ""
    FACEBOOK_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/facebook/callback"
    # Instagram API with Unified Login — Facebook Login for Business configuration
    # id. When set, permissions come from the Meta app configuration rather than
    # a legacy OAuth scope list, and consent returns a system-user token.
    INSTAGRAM_CONFIG_ID: str = ""
    # Optional comma-separated IG user ids to probe when Meta returns no
    # assigned_instagram_accounts for an app/account in the same portfolio.
    INSTAGRAM_FALLBACK_ACCOUNT_IDS: str = ""
    FACEBOOK_USERNAME: str = ""
    FACEBOOK_PASSWORD: str = ""

    # Messenger Platform — webhook verification token (set in Meta app dashboard)
    MESSENGER_VERIFY_TOKEN: str = "cloudless_messenger_verify"
    # WhatsApp Business Cloud API — webhook verification token
    WHATSAPP_VERIFY_TOKEN: str = "cloudless_whatsapp_verify"
    # Telegram Bot API — public HTTPS base for setWebhook (…/api/v1)
    TELEGRAM_WEBHOOK_BASE: str = "https://social.cloudless.gr/api/v1"
    # Facebook App Secret for webhook signature verification (same as FACEBOOK_CLIENT_SECRET for Meta apps)
    FACEBOOK_APP_SECRET: str = ""
    # Messenger webhook sidecar URL (async event processing)
    MESSENGER_SIDECAR_URL: str = ""

    THREADS_CLIENT_ID: str = ""
    THREADS_CLIENT_SECRET: str = ""
    THREADS_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/threads/callback"

    TIKTOK_CLIENT_KEY: str = ""
    TIKTOK_CLIENT_SECRET: str = ""
    TIKTOK_REDIRECT_URI: str = "http://localhost:8083/api/v1/auth/oauth/tiktok/callback"

    # TikTok Private API (tiktokflow / tiktok-private-api)
    # Used for profile writes (nickname, signature/bio, avatar, unique ID)
    # that the official Display API does not support.  The signing server
    # handles X-Argus / X-Ladon / X-Gorgon request signing.
    TIKTOK_PRIVATE_API_KEY: str = ""

    # TikTok Browser Automation sidecar (Playwright)
    # RESTful HTTP wrapper around Playwright for TikTok settings that the
    # official Display API does not expose: privacy toggles, notification
    # preferences, ad settings, accessibility, business verification form.
    # Captcha-gated writes (bio, avatar, nickname) are NOT supported.
    TIKTOK_BROWSER_SIDECAR_URL: str = "http://tiktok-browser-sidecar:9224"

    # LinkedIn Browser Automation sidecar (Playwright)
    # RESTful HTTP wrapper for LinkedIn profile management that the official
    # API does not expose: headline, about, cover photo, profile picture,
    # website, location, experience, education, skills, and Company Page
    # management (about, logo, cover, specialties, website).
    LINKEDIN_BROWSER_SIDECAR_URL: str = "http://linkedin-browser-sidecar:9225"
    # Kill switch for the dedicated LinkedIn Chromium sidecar. Set
    # LINKEDIN_SIDECAR_ENABLED=0 to run LinkedIn publishing API-only
    # (text/image/link/document/video all covered by the official API);
    # the newsletter surface falls back to the shared browser-novnc bridge.
    LINKEDIN_SIDECAR_ENABLED: bool = True
    # Emergency throttle for LinkedIn profile-data lanes (feed ingest,
    # DM polling, page invites, newsletter-subscriber pull). Set true in
    # .env while the account is restricted or under review — those beat
    # entries are dropped at beat startup; API publishing is unaffected.
    LINKEDIN_SCRAPE_PAUSED: bool = False

    # Facebook Browser Automation sidecar (Playwright)
    # RESTful HTTP wrapper around Playwright for Facebook personal-profile
    # operations the Graph API does not support: personal posting (text,
    # photo, link, video), bio edits, profile picture, cover photo, website.
    # Also supports Page-mode posting via /page/* endpoints.
    FACEBOOK_BROWSER_SIDECAR_URL: str = "http://facebook-browser-sidecar:9226"

    # Twitter v1.0a app credentials (for media upload via v1.1 API)
    TWITTER_API_KEY: str = ""
    TWITTER_API_SECRET: str = ""
    TWITTER_ACCESS_TOKEN: str = ""
    TWITTER_ACCESS_TOKEN_SECRET: str = ""
    # When the stored OAuth2 bearer 401s, retry requests via the OAuth1.0a
    # env creds (TWITTER_API_KEY/SECRET + ACCESS_TOKEN/SECRET). Read from
    # /app/.env so it can be flipped without a container recreate.
    X_OAUTH1_FALLBACK: bool = False

    # Bluesky account MAIN password — enables unattended app-password
    # rotation in the daily credential sweep when the stored app password
    # dies (401). Read from /app/.env so it works without a recreate.
    BSKY_MAIN_PASSWORD: str = ""

    # Free X web fallback (tweety/twscrape over x.com's cookie-authenticated
    # GraphQL API) used when the official API returns 402 credits-depleted /
    # UsageCapExceeded / quota 429. Cookie auth ONLY (never password login).
    # Off by default — web automation violates X ToS and risks suspension.
    # See docs/superpowers/guides/17-x-web-fallback.md.
    X_WEB_FALLBACK_ENABLED: bool = False
    X_WEB_AUTH_TOKEN: str = ""
    X_WEB_CT0: str = ""
    # Optional full cookie export: JSON object {name: value} or a list of
    # {"name": ..., "value": ...} objects (browser-extension export format).
    X_WEB_COOKIES_JSON: str = ""
    # Optional outbound proxy for x.com requests (http://... or socks5://...).
    X_WEB_PROXY: str = ""
    X_WEB_MAX_POSTS_PER_DAY: int = 5
    X_WEB_MIN_GAP_MINUTES: int = 10
    X_WEB_MAX_GAP_MINUTES: int = 30
    X_WEB_BREAKER_HOURS: float = 6.0
    X_WEB_ANALYTICS_MIN_INTERVAL_HOURS: float = 6.0
    # Upper bound on per-tweet detail lookups per analytics cycle (targets not
    # already covered by the one-page timeline fetch).
    X_WEB_ANALYTICS_MAX_TWEET_LOOKUPS: int = 10
    # Fallback persistence for breaker/rate-limit state when Redis is down.
    # Default lives on the uploads bind mount shared by social-api and every
    # worker, so all containers still see the same breaker.
    X_WEB_STATE_FILE: str = "/app/uploads/.x_web_state.json"
    # Capacity deferral bounds (X API credits/429, x_web cap/gap/breaker):
    # a deferred target stays pending and is re-queued for the time capacity
    # returns. After this many hours (from the queue row's creation) or this
    # many deferrals it fails with a clear error + Slack alert.
    PUBLISH_DEFER_MAX_HOURS: float = 72.0
    PUBLISH_DEFER_MAX_COUNT: int = 500
    # Fallback backoff when X gives no reset time (402 credits-depleted,
    # usage-capped, fallback unavailable/unconfigured).
    X_CAPACITY_BACKOFF_MINUTES: int = 60
    # Beat safety net: re-queue X targets stuck failed/skipped with a
    # capacity-type error (legacy rows from before deferral existed).
    X_CAPACITY_SWEEP_ENABLED: bool = True

    # Media serving — set to a publicly reachable base URL so Instagram
    # can fetch images. E.g. https://yourdomain.com or an ngrok URL.
    # When empty, Instagram posts without images fall back gracefully.
    MEDIA_PUBLIC_BASE_URL: str = ""

    # Cloudflare R2 (free object storage / free egress)
    # R2 is used via the Cloudflare REST API (PUT object, max 300MB) or the
    # S3-compatible API. R2_PUBLIC_URL must end with a trailing slash.
    R2_BUCKET_NAME: str = ""
    R2_PUBLIC_URL: str = ""
    R2_API_BASE: str = "https://api.cloudflare.com/client/v4"
    # S3-compatible credentials for presigned upload/download URLs.
    # If not set, presigned URLs are unavailable and the REST API is used
    # for server-side uploads.
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_S3_ENDPOINT: str = ""
    # Analytics datalake bucket (cloudless.gr lakehouse) — separate from the
    # media bucket; the same Cloudflare API token writes both.
    DATALAKE_R2_BUCKET: str = "datalake-bucket"
    # Tempo query-API base for the edge-metrics lake export (HTTP :3200 on omv;
    # the OTLP ingest :4318 is a different listener).
    TEMPO_API_URL: str = "http://192.168.1.200:3200"

    # Swetrix CE (self-hosted cookieless analytics at analytics.cloudless.gr).
    # SWETRIX_PROJECTS is a JSON map of owned domain -> Swetrix project id,
    # e.g. {"cloudless.gr":"9MqhwIADeZo6","social.cloudless.gr":"jncLHvg1XBKD"}.
    # SWETRIX_API_KEY is an analytics:read-scoped key (x-api-key header).
    SWETRIX_API_URL: str = "https://analytics.cloudless.gr"
    SWETRIX_API_KEY: str = ""
    SWETRIX_PROJECTS: str = ""
    SWETRIX_TEAM_ID: str = "10024d25-2ea4-40ea-86c6-ba89f515a2eb"
    SWETRIX_TIMEZONE: str = "Europe/Athens"
    SWETRIX_LOOKBACK_DAYS: int = 90

    # Microsoft Clarity (consent-gated tag on cloudless.gr — sees fewer
    # sessions than Swetrix but adds UX-friction signals: dead/rage/error
    # clicks, excessive scroll, script errors, scroll depth). Data Export
    # API token lives in the SecretStore as CLARITY_API_TOKEN; the env var
    # is only an override. Dimensions are pulled per-day into
    # ``clarity_insights`` AnalyticsEvents → datalake.
    CLARITY_API_TOKEN: str = ""
    CLARITY_PROJECT_ID: str = "zjkh7uzevc"
    CLARITY_TEAM_ID: str = "10024d25-2ea4-40ea-86c6-ba89f515a2eb"
    CLARITY_NUM_DAYS: int = 3

    # Webhook fired after every successful publish. Payload is a JSON object:
    # {event, post_id, platform, account_id, platform_url, published_at,
    #  workflow_run_id, workflow_id}
    PUBLISH_SUCCESS_WEBHOOK_URL: str = ""
    # Optional: Slack Incoming Webhook for publish successes → #socialauto-publishing.
    # This is intentionally separate from PUBLISH_SUCCESS_WEBHOOK_URL, which is a
    # generic JSON webhook intended for external automation.
    SLACK_PUBLISHING_WEBHOOK_URL: str = ""
    SLACK_PUBLISHING_CHANNEL_ID: str = ""  # bot-token fallback channel; default: SLACK_CHANNEL_ID
    NEWSLETTER_SERVICE_TOKEN: str = ""  # shared secret: cloudless.gr newsletter cron → cover endpoint
    OPS_WATCHER_AGENT_TOKEN: str = ""  # shared secret: host watcher-agent → /ops/watchers/due|result
    # IntraVox intranet feed widgets → GET /api/v1/service-feed/* (read-only).
    # INTRANET_FEED_TEAM_ID pins the exposed team; empty = team with the most
    # active connected accounts.
    INTRANET_FEED_TOKEN: str = ""
    INTRANET_FEED_TEAM_ID: str = ""

    # MinIO (internal object storage)
    MINIO_ENDPOINT: str = "minio:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_BUCKET: str = "social-media"
    MINIO_SECURE: bool = False

    # Nextcloud WebDAV export — mirrors media assets to the omv workspace
    # (cloud.cloudless.gr). NEXTCLOUD_DAV_URL is the per-user files root,
    # e.g. https://cloud.cloudless.gr/remote.php/dav/files/you@example.com
    # Auth: Nextcloud app password (never the account login password).
    NEXTCLOUD_EXPORT_ENABLED: bool = False
    NEXTCLOUD_DAV_URL: str = ""

    # Google sources — Photos Picker + Drive import share the OAuth client
    GOOGLE_PHOTOS_CLIENT_ID: str = ""
    GOOGLE_PHOTOS_CLIENT_SECRET: str = ""
    GOOGLE_PHOTOS_REFRESH_TOKEN: str = ""
    GOOGLE_DRIVE_REFRESH_TOKEN: str = ""
    NEXTCLOUD_USERNAME: str = ""
    NEXTCLOUD_APP_PASSWORD: str = ""
    NEXTCLOUD_EXPORT_ROOT: str = "SocialAuto"
    # Nextcloud Talk notification transport — dual-posts every Slack
    # notification into Talk rooms (Slack migration target).
    NEXTCLOUD_TALK_NOTIFY: bool = False
    NEXTCLOUD_TALK_ROOM: str = ""  # "SocialAuto Ops" room token
    NEXTCLOUD_TALK_ROOM_ALERTS: str = ""  # "SocialAuto Approvals" room token
    NEXTCLOUD_TALK_ROOM_CHANGELOG: str = ""  # "Cloudless Changelog" room token
    TALK_BRIDGE_ENABLED: bool = False  # per-contact Talk rooms ↔ FB/IG/LinkedIn DMs
    TALK_BRIDGE_POLL_S: int = 180  # beat cadence for room sync + inbound mirror
    NEXTCLOUD_BASE_URL: str = ""  # https://cloud.cloudless.gr
    # Shared secret for the Talk webhook bot (occ talk:bot:install) —
    # verifies inbound commands and signs outbound bot replies.
    NEXTCLOUD_TALK_BOT_SECRET: str = ""
    # Nextcloud data-sync — pushes follower metrics into Tables and the
    # post pipeline into Deck so the workspace stays live (idempotent).
    NEXTCLOUD_SYNC_ENABLED: bool = False
    NEXTCLOUD_TABLE_ID: int = 0  # Tables table id (SocialAuto Metrics)
    NEXTCLOUD_DECK_BOARD_ID: int = 0  # Deck board id (Content Pipeline)
    # When set, only this team's rows sync to the shared NC surfaces —
    # keeps other teams' metrics/posts off a board all readers share.
    NEXTCLOUD_SYNC_TEAM_ID: str = ""

    # Company brain — nightly journal of real outcomes into Chroma
    # team_<id>_brain (semantic recall for agents) + a Nextcloud Notes
    # entry per day (owner-visible governance). Fail-silent when Chroma
    # or Nextcloud are unreachable.
    COMPANY_BRAIN_ENABLED: bool = True
    COMPANY_BRAIN_HOUR: int = 23  # Europe/Athens via Celery timezone
    COMPANY_BRAIN_MINUTE: int = 45  # Europe/Athens via Celery timezone

    # Slack ops journal — daily scan of the SocialAuto workspace alert
    # channels → Nextcloud Note + company-brain memory line.
    SLACK_OPS_JOURNAL_HOUR: int = 7  # Europe/Athens via Celery timezone
    SLACK_OPS_JOURNAL_MINUTE: int = 0

    # Kakkava corpus — the Visibility Era source folder (PDFs/md/html)
    # bind-mounted read-only from the host OneDrive path. Ingested into
    # Chroma team_<id>_doctrine for semantic recall during generation.
    KAKKAVA_DIR: str = "/mnt/kakkava"
    KAKKAVA_SYNC_ENABLED: bool = True
    KAKKAVA_SYNC_HOUR: int = 5  # Europe/Athens via Celery timezone
    KAKKAVA_SYNC_MINUTE: int = 50  # Europe/Athens via Celery timezone

    # Admin user auto-seeding
    SOCIAL_ADMIN_EMAIL: str = ""
    SOCIAL_ADMIN_PASSWORD: str = ""
    SOCIAL_ADMIN_NAME: str = "Admin User"

    # Slack daily digest (#socialauto)
    # Prefer Incoming Webhook URL; alternatively bot/user token + channel id.
    SLACK_WEBHOOK_URL: str = ""
    SLACK_BOT_TOKEN: str = ""
    SLACK_ACCESS_TOKEN: str = ""  # Slack CLI / OAuth access (xoxe.xoxp- / xoxb-)
    SLACK_REFRESH_TOKEN: str = ""
    # Default is the current live channel id in the Cloudless workspace.
    # Override in /app/.env (mounted from host) for your own Slack workspace.
    SLACK_CHANNEL_ID: str = "C0C1F1K3DDF"  # #socialauto
    SLACK_DIGEST_HOUR: int = 9  # Europe/Athens via Celery timezone
    # ntfy alert fan-out — severity alerts also publish to the phone's ntfy
    # app (self-hosted ntfy.cloudless.gr; Bearer token, write-only user).
    NTFY_ALERT_BASE_URL: str = ""
    NTFY_ALERT_TOKEN: str = ""
    NTFY_ALERT_TOPIC: str = "cloudless-alerts"
    # Daily strategy email (insights engine → action playbook).
    STRATEGY_REPORT_HOUR: int = 9  # Europe/Athens via Celery timezone
    STRATEGY_REPORT_MINUTE: int = 0  # Europe/Athens via Celery timezone
    # Daily monetization report (program gates → strategy → auto-scheduled
    # posts) — runs before the strategy brief so actions land on the calendar.
    MONETIZATION_REPORT_HOUR: int = 8  # Europe/Athens via Celery timezone
    MONETIZATION_REPORT_MINUTE: int = 30  # Europe/Athens via Celery timezone
    # Central brain — daily snapshot → decide → journal → dispatch sweep.
    # Runs before the monetization report so its scheduled posts are on the
    # calendar when the briefs generate.
    CENTRAL_BRAIN_HOUR: int = 6  # Europe/Athens via Celery timezone
    CENTRAL_BRAIN_MINUTE: int = 30  # Europe/Athens via Celery timezone
    # Engineering brain — the meta-orchestrator. Sweeps ops_incidents for
    # failures the ops-agent's whitelisted reruns could not fix (or critical
    # incidents past the grace window) and delegates them as agent-ready
    # GitHub issues + Telegram alerts. Reconciles (closes) issues whose
    # incidents auto-resolved. Read-only against the stack: delegation,
    # never execution. Interval is minutes between sweeps.
    ENG_BRAIN_ENABLED: bool = True
    ENG_BRAIN_INTERVAL_MINUTES: int = 30
    ENG_BRAIN_MIN_AGE_MINUTES: int = 60  # ops-agent gets the first hour alone
    ENG_BRAIN_MAX_DELEGATIONS: int = 3  # new issues per sweep, anti-spam cap
    ENG_BRAIN_LLM_ENABLED: bool = True  # advisory packet polish only
    ENG_BRAIN_GITHUB_REPO: str = "Themis128/cu130-slim"
    # Personal-access token with issues:write on ENG_BRAIN_GITHUB_REPO.
    # Empty disables the sweep to a no-op (logged, never fatal).
    GITHUB_TOKEN: str = ""
    # Funnel brain — daily decision sweep over funnel_persons (Phase 3:
    # reversible dispatches armed). Runs after central-brain so it sees
    # the same morning's journal context.
    FUNNEL_BRAIN_HOUR: int = 6  # Europe/Athens via Celery timezone
    FUNNEL_BRAIN_MINUTE: int = 45  # Europe/Athens via Celery timezone
    FUNNEL_BRAIN_PROOF_HOUR: int = 7  # post-sweep proof margin, Europe/Athens
    FUNNEL_BRAIN_PROOF_MINUTE: int = 20
    # Phase 3 kill-switch: false drops the sweep back to observe mode
    # (decisions logged, nothing dispatched).
    FUNNEL_BRAIN_DISPATCH_ENABLED: bool = True
    # Phase 4: LLM prose polish of decision instruction/reason text via DMR.
    # Advisory only — kind/priority/approval/caps are never LLM-touched.
    FUNNEL_BRAIN_LLM_ENABLED: bool = True
    # Funnel reports — exec digest daily (publishing truth + funnel + money),
    # lead pulse + attribution folded into it (builders stay for on-demand),
    # content weekly, funnel economics monthly. Europe/Athens via Celery.
    EXEC_DIGEST_HOUR: int = 7
    EXEC_DIGEST_MINUTE: int = 45
    LEAD_PULSE_HOUR: int = 10
    LEAD_PULSE_MINUTE: int = 30
    ATTRIBUTION_DIGEST_HOUR: int = 11
    ATTRIBUTION_DIGEST_MINUTE: int = 0
    CONTENT_WEEKLY_DAY: int = 1  # Monday (Celery crontab)
    CONTENT_WEEKLY_HOUR: int = 8
    CONTENT_WEEKLY_MINUTE: int = 30
    FUNNEL_MONTHLY_DAY: int = 1  # 1st of month
    FUNNEL_MONTHLY_HOUR: int = 9
    FUNNEL_MONTHLY_MINUTE: int = 0
    # LLM refinement pass — the rule-scored post decisions are rewritten by
    # the inference chain (DMR → Cloudflare fallback) using company-brain
    # recall + platform-fit knowledge. Fail-soft: any error keeps the
    # rule-based plan. Health decisions are never LLM-touched.
    CENTRAL_BRAIN_LLM_ENABLED: bool = True
    # Comma-separated platform allowlist for report-driven scheduling
    # (schedule_report_actions). Empty = all platforms eligible. Use while a
    # platform's credentials are dead (e.g. Meta re-auth pending) so briefs
    # keep generating copy but only healthy channels get scheduled.
    POSTING_PLATFORM_FOCUS: str = ""

    # Slack alerts (#socialauto-alerts) — warnings/errors and operational failures.
    # Prefer Incoming Webhook URL to the alerts channel; alternatively reuse
    # SLACK_BOT_TOKEN / SLACK_ACCESS_TOKEN + a dedicated alerts channel id.
    SLACK_ALERTS_WEBHOOK_URL: str = ""
    SLACK_ALERTS_CHANNEL_ID: str = ""

    # Billing usage / revenue digest → billing channel (provider-agnostic).
    # Preferred: SLACK_BILLING_* Incoming Webhook or channel id.
    # Legacy SLACK_PADDLE_* names are honored as fallbacks.
    SLACK_BILLING_WEBHOOK_URL: str = ""
    SLACK_BILLING_CHANNEL_ID: str = ""
    SLACK_BILLING_DIGEST_HOUR: int | None = None  # falls back to SLACK_PADDLE_DIGEST_HOUR

    @field_validator("SLACK_BILLING_DIGEST_HOUR", mode="before")
    @classmethod
    def _empty_digest_hour_is_none(cls, v):
        if v in ("", None):
            return None
        return v

    SLACK_PADDLE_WEBHOOK_URL: str = ""
    SLACK_PADDLE_CHANNEL_ID: str = ""
    SLACK_PADDLE_DIGEST_HOUR: int = 10  # Europe/Athens via Celery timezone

    # User support / troubleshooting reports → #support (or #socialauto-support)
    # Preferred: Incoming Webhook added to the support channel.
    # Fallback: reuse SLACK_BOT_TOKEN / SLACK_ACCESS_TOKEN + SLACK_SUPPORT_CHANNEL_ID.
    SLACK_SUPPORT_WEBHOOK_URL: str = ""
    SLACK_SUPPORT_CHANNEL_ID: str = ""

    # Lead capture notifications (Meta organic messaging → SocialAuto Leads)
    # Optional. When empty, lead notifications fall back to SLACK_WEBHOOK_URL / SLACK_CHANNEL_ID.
    SLACK_LEADS_WEBHOOK_URL: str = ""
    SLACK_LEADS_CHANNEL_ID: str = ""

    # LinkedIn Ads daily report — dedicated Slack channel for the active
    # campaign digest (falls back to SLACK_WEBHOOK_URL / SLACK_CHANNEL_ID).
    SLACK_ADS_WEBHOOK_URL: str = ""
    SLACK_ADS_CHANNEL_ID: str = ""

    # Telegram channel notifications — joins/leaves/membership events go to
    # #socialauto-telegram (falls back to SLACK_WEBHOOK_URL / SLACK_CHANNEL_ID).
    SLACK_TELEGRAM_WEBHOOK_URL: str = ""
    SLACK_TELEGRAM_CHANNEL_ID: str = ""
    # Email recipient for Telegram channel events (falls back to DIGEST_EMAIL_TO).
    TELEGRAM_NOTIFY_EMAIL: str = ""
    # Campaign tracked by the daily 10:00 report + the date reports stop.
    LINKEDIN_ADS_CAMPAIGN_ID: str = ""
    LINKEDIN_ADS_END_DATE: str = ""  # ISO date, e.g. "2026-10-01"
    LINKEDIN_ADS_CREDIT_EUR: float = 0.0  # promo credit on the ad account (0 = hide)
    # When set (ISO date), CREDIT_EUR is the credit balance REMAINING as of
    # that date — the report subtracts spend since AS_OF, not lifetime spend.
    LINKEDIN_ADS_CREDIT_AS_OF: str = ""
    LINKEDIN_ADS_EMAIL_TO: str = ""  # falls back to DIGEST_EMAIL_TO

    # Daily free-promotion scan (Europe/Athens via Celery timezone).
    # Sweeps the digest mailbox for ad-credit/coupon/promo mail, pulls live
    # LinkedIn credit state, flags near/unlocked creator-program gates, and
    # lists console-only promo surfaces. Read-only — never claims or spends.
    PROMO_SCAN_HOUR: int = 8
    PROMO_SCAN_MINUTE: int = 0
    PROMO_SCAN_LOOKBACK_DAYS: int = 2  # covers the weekend gap on Mondays
    PROMO_SCAN_EMAIL_TO: str = ""  # falls back to DIGEST_EMAIL_TO
    # Mailbox identity falls back to the SMTP_* account (dovecot SASL).
    PROMO_SCAN_IMAP_HOST: str = ""  # falls back to SMTP_HOST
    PROMO_SCAN_IMAP_PORT: int = 993
    PROMO_SCAN_MAILBOX: str = ""  # falls back to SMTP_USER
    PROMO_SCAN_IMAP_PASS: str = ""  # falls back to SMTP_PASSWORD

    # n8n: optional Slack Incoming Webhook URL for workflow failures.
    # If empty, n8n workflows should fall back to SLACK_ALERTS_WEBHOOK_URL.
    N8N_ERROR_SLACK_WEBHOOK_URL: str = ""

    # Optional: webhook fired after a lead is captured (ideal for n8n).
    # Payload: {event: "lead.created", lead: {...}}
    LEAD_CREATED_WEBHOOK_URL: str = ""

    # Optional: Cloudless app webhook for lead upserts (create or update).
    # When set, SocialAuto POSTs a best-effort JSON payload after any lead create/update
    # that actually changes persisted data.
    #
    # Env:
    # - CLOUDLESS_LEADS_WEBHOOK_URL: e.g. https://cloudless.gr/api/webhooks/socialauto-leads
    # - CLOUDLESS_LEADS_WEBHOOK_SECRET: sent as X-SocialAuto-Webhook-Secret
    CLOUDLESS_LEADS_WEBHOOK_URL: str = ""
    CLOUDLESS_LEADS_WEBHOOK_SECRET: str = ""

    # EspoCRM (cloudless.gr CRM, self-hosted on omv k3s) — read access for
    # campaign audiences + the client catalog. The public URL is behind
    # Cloudflare Access; the stack uses the cluster NodePort with a dedicated
    # `socialauto` API user (X-Api-Key).
    ESPOCRM_BASE_URL: str = ""  # e.g. http://192.168.1.200:30700
    ESPOCRM_API_KEY: str = ""
    MAUTIC_BASE_URL: str = ""  # e.g. http://mautic:80
    MAUTIC_USERNAME: str = ""  # admin user email (basic auth)
    MAUTIC_PASSWORD: str = ""
    MAUTIC_PUBLIC_HOST: str = ""  # canonical host for Host header
    FUNNEL_INGEST_TOKEN: str = ""  # shared token for /funnel/conversion posts
    FUNNEL_DECISION_ACTION_SECRET: str = ""  # HMAC key for ntfy approve/reject tokens (falls back to JWT_SECRET_KEY)

    # Website analytics ingestion from cloudless.gr.
    # Each tenant manages its own sink credentials; these defaults apply only to the
    # shared cloudless.gr domain when no per-tenant config exists.
    CLOUDLESS_WEB_ANALYTICS_DOMAIN: str = "cloudless.gr"
    CLOUDLESS_WEB_ANALYTICS_SECRET: str = ""
    CLOUDLESS_WEB_ANALYTICS_TEAM_ID: str = ""

    # Default GA4 / Plausible / Meta CAPI credentials for the env-fallback config.
    GA4_MEASUREMENT_ID: str = ""
    GA4_API_SECRET: str = ""
    PLAUSIBLE_DOMAIN: str = ""
    PLAUSIBLE_API_URL: str = "https://plausible.io/api/event"
    PLAUSIBLE_API_KEY: str = ""
    META_PIXEL_ID: str = ""
    META_CAPI_ACCESS_TOKEN: str = ""

    # Free email digests → tbaltzakis@cloudless.gr mailbox (dedicated client / dovecot)
    # EMAIL_PROVIDER=smtp|local|cloudflare
    # smtp = Resend (same free relay as omv-ha mail); cloudflare = paid, unused
    EMAIL_PROVIDER: str = "smtp"
    SMTP_HOST: str = "smtp.resend.com"
    SMTP_PORT: int = 587
    SMTP_USER: str = "resend"
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SMTP_SSL_VERIFY: bool = True
    SMTP_FROM: str = "noreply@cloudless.gr"
    DIGEST_EMAIL_TO: str = "tbaltzakis@cloudless.gr"
    DIGEST_EMAIL_ISSUES_ONLY: bool = False
    # Comma-separated fnmatch patterns for recipients we never mail — CI/e2e
    # test registrations point at mailboxes that don't exist and Postfix
    # bounces them back to the admin inbox (550 5.1.1).
    EMAIL_SUPPRESS_ADDR_PATTERNS: str = "ci-test*@*,*e2e*@*,reset-*@*,*@*.invalid,*@example.com,*@example.org,*@example.net,*@socialauto.dev"
    CLOUDFLARE_EMAIL_API_TOKEN: str = ""  # unused unless EMAIL_PROVIDER=cloudflare (paid)
    # mail-outbound CF worker (send_email binding) — preferred additive lane.
    # When enabled + configured, send_email tries the worker FIRST and falls
    # back to the normal provider on any error — identical behavior when off.
    CF_EMAIL_ENABLED: bool = False
    MAIL_OUTBOUND_URL: str = ""  # e.g. https://mail-outbound.<acct>.workers.dev/send
    MAIL_OUTBOUND_TOKEN: str = ""  # shared Bearer secret (wrangler secret)
    # interview-coach CF worker proxy — voice ML-interview coach backend
    # (STT/TTS/classify/chat-with-CV-RAG/session log). The worker holds its
    # own D1/Vectorize/Durable-Object state; this is a thin authenticated
    # proxy so the console can drive it without the worker AUTH_SECRET.
    INTERVIEW_COACH_URL: str = ""  # e.g. https://interview-coach.<acct>.workers.dev
    INTERVIEW_COACH_KEY: str = ""  # worker AUTH_SECRET, sent as x-key
    # Public funnel: email the Cloud Migration Playbook to /leads/public signups.
    # Default link is the copy on the public cloudless.gr site: social.cloudless.gr
    # (FRONTEND_URL) sits behind Cloudflare Access, so leads cannot open it there.
    # Set PLAYBOOK_URL="" to fall back to
    # f"{FRONTEND_URL}/playbooks/cloud-migration-playbook.pdf".
    PLAYBOOK_EMAIL_ENABLED: bool = True
    PLAYBOOK_URL: str = "https://cloudless.gr/playbooks/cloud-migration-playbook.pdf"

    # Autonomous email drip engine — daily sweep that clones the marked
    # template campaigns (draft EmailCampaigns with meta_data.drip_template =
    # "first_approach" | "renewal") and mails only recipients who never got
    # that drip/cycle. Per-recipient dedupe lives in email_recipients; the
    # campaign-level similarity gate is bypassed for drip clones.
    EMAIL_DRIP_ENABLED: bool = True
    EMAIL_DRIP_HOUR: int = 8  # Europe/Athens via Celery timezone
    EMAIL_DRIP_MINUTE: int = 20  # before the 09:00 digest
    EMAIL_DRIP_RENEWAL_LOOKAHEAD_DAYS: int = 30
    EMAIL_DRIP_RENEWAL_PERIOD_DAYS: int = 365
    EMAIL_DRIP_AIE_ENABLED: bool = True  # Oxford AIE 4-step course sequence
    EMAIL_DRIP_EVERGREEN_ENABLED: bool = True  # monthly dormant-lead value track
    EMAIL_DRIP_EVERGREEN_GAP_DAYS: int = 30  # days of total drip silence before evergreen
    EMAIL_DRIP_AIE_GAP_DAYS: int = 7  # days between course steps
    LEAD_RESEARCH_ENABLED: bool = True
    LEAD_RESEARCH_HOUR: int = 8  # Europe/Athens via Celery timezone
    LEAD_RESEARCH_MINUTE: int = 40  # after the 08:20 drip, before the 09:00 digest
    # CRM hygiene — EspoCRM user id to own unassigned leads; empty = the
    # API user itself (automation claims ownership).
    CRM_HYGIENE_ASSIGNEE_ID: str = ""

    # CRM lifecycle — hot leads (score >= 65, real email) auto-convert to
    # Contact+Opportunity via Espo's own convert action. Same rule the
    # cloudless.gr contact path already applies.
    CRM_CONVERT_ENABLED: bool = True

    # Autonomous agency pipeline — Front Desk triage → Architect site audit →
    # proposal draft → 14-day PM loop. All outbound mail stays human-gated:
    # AGENCY_PROPOSAL_AUTOSEND exists only for the earned-autonomy graduation
    # path (workforce_audit ladder) and defaults OFF.
    AGENCY_ENABLED: bool = True
    AGENCY_AUDIT_MAX_PER_RUN: int = 5
    # Triage sweep external-call budget (soft limit is 300s): count cap bounds
    # the happy path, the wall-clock budget bounds a wedged/slow EspoCRM —
    # deferred leads resume on the next beat via the triage markers.
    AGENCY_TRIAGE_MAX_PER_RUN: int = 40
    AGENCY_TRIAGE_BUDGET_S: int = 240
    # Same contract for the mail-sending sweeps (120s soft limit): cap
    # external sends per run + wall-clock budget; unstamped rows resume.
    AGENCY_PM_MAX_PER_RUN: int = 20
    AGENCY_PM_BUDGET_S: int = 90
    AGENCY_POST_CONSULT_MAX_PER_RUN: int = 15
    AGENCY_POST_CONSULT_BUDGET_S: int = 90
    AGENCY_PROPOSAL_AUTOSEND: bool = False
    # Guarded autosend only fires when every deterministic check passes
    # (completed audit, catalog services, in-band price, valid non-synthetic
    # recipient, no opt-out/reply signals); this caps sends per UTC day.
    AGENCY_AUTOSEND_DAILY_CAP: int = 5
    # Stripe checkouts below this amount never kick off a 14-day project —
    # a €9 checklist sale is not a consulting engagement.
    AGENCY_STRIPE_PROJECT_MIN_EUR: int = 500
    # cloudless.gr /api/checkout/agency minter — proposals embed a Stripe
    # payment link so checkout.session.completed → Closed Won → won_sweep
    # closes the money loop without a human invoicing step.
    AGENCY_CHECKOUT_URL: str = ""

    # CRM engagement — IMAP reply write-back; reuses the dovecot mailbox
    # identity (PROMO_SCAN_IMAP_* fallbacks → SMTP_*). Dedupes on the
    # "Reply received" note marker.
    CRM_ENGAGEMENT_ENABLED: bool = True
    CRM_ENGAGEMENT_LOOKBACK_DAYS: int = 7

    # Outbound engagement — human approval gate for comments/reposts.
    # When true (default), AUTONOMY_LEVEL can never auto-post comments,
    # reposts or duet_flags; only likes stay automatic. Set false to restore
    # AUTONOMY_LEVEL>=2 auto-approval. Read via os.environ in worker code
    # (same style as AUTONOMY_LEVEL / ENGAGE_*).
    COMMENT_REQUIRE_APPROVAL: bool = True

    # Paddle Billing (monetization). sandbox until PADDLE_ENVIRONMENT=production.
    PADDLE_ENVIRONMENT: str = "sandbox"  # sandbox | production
    PADDLE_API_KEY: str = ""
    PADDLE_CLIENT_TOKEN: str = ""  # client-side token for Paddle.js overlay
    PADDLE_WEBHOOK_SECRET: str = ""
    # Price IDs created in the Paddle catalog; map price_id -> plan_tier.
    PADDLE_PRICE_PRO: str = ""
    PADDLE_PRICE_BUSINESS: str = ""
    PADDLE_PRICE_ENTERPRISE: str = ""
    # Public URL of the frontend — used for Paddle checkout success redirect.
    FRONTEND_URL: str = "https://social.cloudless.gr"

    # Billing provider switch: "paddle" | "polar". Polar is the Merchant of
    # Record replacement after Paddle's policy rejection of AI products.
    BILLING_PROVIDER: str = "paddle"

    # Polar.sh Billing (Merchant of Record). sandbox until POLAR_ENVIRONMENT=production.
    POLAR_ENVIRONMENT: str = "sandbox"  # sandbox | production
    POLAR_ACCESS_TOKEN: str = ""  # Organization Access Token — server-side only
    POLAR_WEBHOOK_SECRET: str = ""  # whsec_/polar_whs_ endpoint secret
    # Polar product IDs; map product_id -> plan_tier. Polar prices are
    # attached to products (one recurring price per product).
    POLAR_PRODUCT_PRO: str = ""
    POLAR_PRODUCT_BUSINESS: str = ""
    POLAR_PRODUCT_ENTERPRISE: str = ""

    # Dodo Payments Billing (Merchant of Record — pays out directly to bank,
    # no Stripe). test_mode until DODO_ENVIRONMENT=live_mode.
    DODO_ENVIRONMENT: str = "test_mode"  # test_mode | live_mode
    DODO_PAYMENTS_API_KEY: str = ""  # server-side only
    DODO_WEBHOOK_SECRET: str = ""  # whsec_ endpoint secret
    DODO_PRODUCT_PRO: str = ""
    DODO_PRODUCT_BUSINESS: str = ""
    DODO_PRODUCT_ENTERPRISE: str = ""

    @property
    def dodo_api_base(self) -> str:
        if self.DODO_ENVIRONMENT.strip().lower() == "live_mode":
            return "https://live.dodopayments.com"
        return "https://test.dodopayments.com"

    @property
    def dodo_product_tiers(self) -> dict[str, str]:
        """product_id -> plan_tier for Dodo products configured in env."""
        return {
            k: v
            for k, v in {
                self.DODO_PRODUCT_PRO: "pro",
                self.DODO_PRODUCT_BUSINESS: "business",
                self.DODO_PRODUCT_ENTERPRISE: "enterprise",
            }.items()
            if k
        }

    @property
    def polar_api_base(self) -> str:
        if self.POLAR_ENVIRONMENT.strip().lower() == "production":
            return "https://api.polar.sh/v1"
        return "https://sandbox-api.polar.sh/v1"

    @property
    def polar_product_tiers(self) -> dict[str, str]:
        """product_id -> plan_tier for Polar products configured in env."""
        return {
            k: v
            for k, v in {
                self.POLAR_PRODUCT_PRO: "pro",
                self.POLAR_PRODUCT_BUSINESS: "business",
                self.POLAR_PRODUCT_ENTERPRISE: "enterprise",
            }.items()
            if k
        }

    @property
    def billing_provider(self) -> str:
        """Normalized active billing provider."""
        provider = self.BILLING_PROVIDER.strip().lower()
        return provider if provider in {"paddle", "polar", "dodo"} else "paddle"

    @property
    def paddle_api_base(self) -> str:
        if self.PADDLE_ENVIRONMENT.strip().lower() == "production":
            return "https://api.paddle.com"
        return "https://sandbox-api.paddle.com"

    @property
    def paddle_price_tiers(self) -> dict[str, str]:
        """price_id -> plan_tier for catalog prices configured in env."""
        return {
            k: v
            for k, v in {
                self.PADDLE_PRICE_PRO: "pro",
                self.PADDLE_PRICE_BUSINESS: "business",
                self.PADDLE_PRICE_ENTERPRISE: "enterprise",
            }.items()
            if k
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Module-level binding for callers that do `from app.core.config import settings`.
# Points to the same lru_cache singleton as get_settings() — not a second instance.
settings = get_settings()


def resolve_cf_token() -> str:
    """Canonical Cloudflare token resolution for direct-env consumers.

    Provisioning writes valid tokens under any of three names; the 2026-11-28
    incident showed consumers reading only CLOUDFLARE_API_TOKEN run tokenless
    even when a valid token exists (messenger sidecar weeks-long outage).
    Order: canonical first, then provisioning alternates.
    """
    import os as _os

    for name in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_AI_API_TOKEN", "CLOUDFLARE_WORKERS_AI_TOKEN"):
        tok = (_os.getenv(name, "") or "").strip()
        if tok:
            return tok
    return ""
