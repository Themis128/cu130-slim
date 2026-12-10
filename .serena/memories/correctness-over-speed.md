# Correctness over speed (owner directive 2026-12-09)

Serena MUST take the time an issue needs to resolve it correctly. Never rush
a serena-driven fix or skip verification to be fast. A half-fixed issue that
needs a rollback costs more than a slow correct fix. Applies especially to
infra mutations (helm, k8s, docker) where verification gates the next step.
