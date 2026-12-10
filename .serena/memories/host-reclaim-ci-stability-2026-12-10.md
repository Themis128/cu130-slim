# host reclaim -> CI runner stability 2026-12-10

The host resource crisis that caused the recurring CI infra flakes is RESOLVED:

- **Root cause chain addressed**: C: at 1.04GB free + host RAM 0.7GB free were
  driving the docker-desktop/vsock flaps that killed self-hosted runner jobs
  (docker.sock loss at init, container Exit(127) waves). C: now 64.9GB free,
  host RAM 6.2GB free. host_gates evening: degraded=none.
- **What changed**: docker_data.vhdx compacted 159.9->129.5GB (two offline
  Optimize-VHD passes); 13.55GB unused images pruned (all unreferenced —
  sleep-managed containers keep theirs by reference); 12G dead rootless-docker
  containerd cache deleted (docker.service disabled+inactive — wrong-daemon
  incident residue); Ubuntu ext4.vhdx is SPARSE — in-guest fstrim punches holes
  host-side with zero downtime.
- **Automation**: VHDReclaim scheduled task (highest privileges) registered —
  home-ops `scripts/vhd-reclaim.sh run` is zero-touch (no UAC), self-reports
  via TG #ops. pagefile moved off C: (+8GB next reboot). c-drive-watch */30
  keeps the floor. Skill: home-ops host-resource-ops.
- **Expected effect**: fewer/no infra flakes of the docker.sock-loss class in
  cu130-slim CI. If they recur, check host_gates_check.py first — the failure
  signature is documented there.
- Sweep state this evening: 6 open PRs all auto-merge armed, zero actionable
  failures, reland drift clean. Runner fleet actively executing (load ~13 is
  work, not distress).

## Tooling follow-up
- home-ops guest-clean-ops skill + guest-clean-review.sh now exist — run the
  audit before concluding guest disk pressure is "real". docker image
  reclaimable refills ~20GB within hours from CI :latest pulls — steady-state,
  not a leak.
