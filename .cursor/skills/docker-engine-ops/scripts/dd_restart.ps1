$procs = Get-Process | Where-Object {
  $_.Path -like '*DockerDesktop*' -or $_.Path -like '*\.docker\cli-plugins\*'
}
foreach ($p in $procs) {
  Write-Output "killing $($p.Id) $($p.Name)"
  Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 8
$left = Get-Process | Where-Object { $_.Path -like '*DockerDesktop*' }
Write-Output "remaining docker procs: $($left.Count)"
Write-Output "starting Docker Desktop..."
Start-Process 'C:\Users\tbaltzakis\AppData\Local\Programs\DockerDesktop\Docker Desktop.exe'
