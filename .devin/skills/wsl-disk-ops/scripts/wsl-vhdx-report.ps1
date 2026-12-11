# wsl-vhdx-report.ps1 - physical vhdx report for the WSL estate (host-side).
# Pure ASCII only (PS 5.1 reads BOM-less UTF-8 as ANSI).
$vhdx = @()
$vhdx += Get-ChildItem 'C:\WSL' -Recurse -Filter *.vhdx -Force -ErrorAction SilentlyContinue
$vhdx += Get-ChildItem "$env:LOCALAPPDATA\Docker\wsl" -Recurse -Filter *.vhdx -Force -ErrorAction SilentlyContinue
$vhdx += Get-ChildItem "$env:LOCALAPPDATA\wsl" -Recurse -Filter *.vhdx -Force -ErrorAction SilentlyContinue
$vhdx | Sort-Object FullName -Unique | ForEach-Object {
  $i = Get-Item $_.FullName
  [PSCustomObject]@{
    Vhdx       = $i.FullName
    PhysicalGB = [math]::Round($i.Length/1GB, 2)
    Sparse     = [bool]($i.Attributes -band [IO.FileAttributes]::SparseFile)
    Modified   = $i.LastWriteTime
  }
} | Format-Table -AutoSize
"C: free: {0:N1} GB" -f ((Get-PSDrive C).Free/1GB)
# Logical (in-guest) usage: run wsl-disk-audit.sh inside the distro.
