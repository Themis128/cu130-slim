# virtiofs trial ARMED for tonight (2026-12-12, owner approved)

Addendum to `virtiofs-trial-plan-2026-12-12`.

Scheduled task `VirtioFS-Trial` registered Windows-side: fires 2026-12-13
03:30 EET, hidden (conhost --headless per popup-free rules), 45-min limit,
running `C:\Users\tbaltzakis\scripts\virtiofs-trial.ps1` — fully automated:
backup .wslconfig, stage WSL reporter over 9p pre-shutdown, insert
virtiofs=true (strict own-line bool), wsl --shutdown, boot-probe retry loop,
five-point verification ladder (fstype=virtiofs, /mnt/c+/mnt/d both present
per #40773, docker engine alive, fsbridge fresh-mount probe, >=30 containers
up), automatic rollback to 9p on ANY failure including unbootable distro,
TG P2 report either way + result file at ~/.local/state/virtiofs-trial-result.txt.
Disarm: `Unregister-ScheduledTask -TaskName VirtioFS-Trial`.

Morning verification lane (next tick): read result file +
`C:\Users\tbaltzakis\scripts\virtiofs-trial.log`, confirm estate healthy,
start 48h flap-count soak if SUCCESS. Success = virtiofs stays permanently;
failure = automatic 9p restore, zero manual steps.
