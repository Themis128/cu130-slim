# Logs-first troubleshooting (owner directive 2026-12-09)

Serena must ALWAYS check the logs BEFORE starting to troubleshoot anything.
No hypothesis-driven action without log evidence first: container stdout,
worker celery traces, sidecar /health + debug endpoints, bridge publish-path
logs, DB error columns — in that order of relevance to the failing lane.
Empty stdout is itself evidence (e.g. linkedin sidecar logs only startup
lines — meaning its runtime evidence lives in /health fields, not logs).
