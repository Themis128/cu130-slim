# request-compact.ps1 - fire the sanctioned vhdx compaction lane or explain the gate.
# Pure ASCII (PS 5.1). Agent shells: calling this is fine; it never stops WSL
# itself - it only starts the existing elevated task when the gate is open.
param([switch]$StatusOnly)

$state = 'D:\DevOptimizer\logs\vhdx-compaction-state.json'
if (Test-Path $state) {
  '--- last compaction state ---'
  Get-Content $state -Raw
}

$devin = Get-Process -Name 'Devin' -ErrorAction SilentlyContinue
if ($devin) {
  'GATE: Devin.exe is running - every lane defers (distro respawns <6 s).'
  'ACTION: close Devin Desktop; Nightly-Vhdx-Compact fires at 03:45,'
  'or run admin-cleanup-elevated.ps1 -ShutdownWsl from an elevated prompt.'
  if (-not $StatusOnly) { exit 2 }
} else {
  'Devin not running - firing Nightly-Vhdx-Compact now.'
  try {
    Start-ScheduledTask -TaskName 'Nightly-Vhdx-Compact' -ErrorAction Stop
    'Started. Transcript: D:\DevOptimizer\logs\ (task output)'
  } catch {
    "Start-ScheduledTask failed: $($_.Exception.Message) - run the task from an elevated prompt or Task Scheduler."
  }
}
$ti = (Get-ScheduledTask -TaskName 'Nightly-Vhdx-Compact' -ErrorAction SilentlyContinue).TaskInfo
if ($ti) { "LastRun: $($ti.LastRunTime)  LastResult: $($ti.LastTaskResult)  NextRun: $($ti.NextRunTime)" }
