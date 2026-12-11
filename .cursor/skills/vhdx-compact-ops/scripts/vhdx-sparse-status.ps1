# vhdx-sparse-status.ps1 - per-vhdx sparse flag + physical size + est. reclaim.
# Pure ASCII (PS 5.1). Read-only.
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
  }
} | Format-Table -AutoSize
'Compare against in-guest df (wsl-disk-audit.sh): physical-minus-logical = pending reclaim.'
