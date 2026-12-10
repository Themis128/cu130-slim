# All publishing via SocialAuto platform (owner directive 2026-12-09)

ALL publishing — every channel, every content type, generated or hand-written —
MUST go through the SocialAuto platform pipelines. Never direct platform API
calls, browser posts, or phone-app posts outside the stack. The pipeline means:
posts/publish_queue rows via /api/v1/content/*, media via media_assets,
captions through the quality gate. Direct calls bypass dedup, quality gates,
audit trail, and metrics — forbidden. If a post genuinely can't go through the
pipeline, STOP and flag to the owner — never improvise a direct publish.
Exception: phone-ADB engagement acts (likes/comments/follows) are not posts.
Serena enforces this in delegation orders: no subagent task may include a
direct-publish shortcut.
