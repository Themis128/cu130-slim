# Docker Desktop zombie sweep + engine recovery
# Idempotent — safe to run whenever Docker Desktop startup is blocked.
param(
  [int]$WaitSeconds = 90
)
$ErrorActionPreference = 'SilentlyContinue'

Write-Output "[sweep] killing lingering docker processes"
Get-Process | Where-Object { $_.Name -match '^(docker|com\.docker|Docker Desktop)' } |
  Stop-Process -Force
Start-Sleep 4
$left = (Get-Process | Where-Object { $_.Name -match '^(docker|com\.docker|Docker Desktop)' }).Count
if ($left -gt 0) {
  Write-Output "[sweep] $left still alive — second pass"
  Get-Process | Where-Object { $_.Name -match '^(docker|com\.docker|Docker Desktop)' } |
    Stop-Process -Force
  Start-Sleep 2
}

Write-Output "[sweep] launching Docker Desktop"
Start-Process 'C:\Program Files\Docker\Docker\Docker Desktop.exe'

$deadline = (Get-Date).AddSeconds($WaitSeconds)
$ok = $false
while ((Get-Date) -lt $deadline) {
  docker.exe ps --format '{{.Names}}' 2>$null | Out-Null
  if ($LASTEXITCODE -eq 0) { $ok = $true; break }
  Start-Sleep 5
}
if ($ok) {
  $running = (docker.exe ps -q 2>$null | Measure-Object).Count
  Write-Output "[sweep] ENGINE-UP running=$running"
} else {
  Write-Output "[sweep] ENGINE-DOWN after ${WaitSeconds}s — escalate to wsl-platform-rescue-ops class 2/3"
}
