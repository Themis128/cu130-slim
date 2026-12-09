# Nextcloud Talk infra ownership (owner directive 2026-12-09)

Serena CONTROLS all Nextcloud Talk infrastructure and keeps it optimal ALWAYS:
- HPB signaling (signal.cloudless.gr), STUN/TURN chain, notify-push, spreed app
  config, talk-bridge (in-process in SocialAuto workers), talk-recording, HPB
  docker services on omv
- "Optimal always" means: continuous verification loops (talk-check.py probes —
  signaling/STUN/core/push), config drift detection, version tracking, and the
  standing TURN gap on the watch list until the ISP public-IPv4 gate resolves
- the bridge is IN-PROCESS (app/services/talk_bridge.py + worker beat task) —
  never look for a talk-bridge container; correctness over speed, 2026-12-09
- Talk feeds the intranet mandate: IntraVox is the intranet, Talk is the
  comms layer — both are serena-owned surfaces of the same platform

