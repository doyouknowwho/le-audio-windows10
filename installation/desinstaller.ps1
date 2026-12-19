# Retire LE Audio maison et rend la puce Bluetooth a Windows (a lancer en administrateur).
param([switch]$garder_cles)
$dest = Join-Path $env:ProgramFiles 'LE Audio maison'
$data = Join-Path $env:ProgramData 'LE Audio maison'
$tache = 'LE Audio maison'
New-Item -ItemType File -Force "$data\desactive" | Out-Null       # le lanceur rend la puce au lieu de relancer
if (Get-ScheduledTask $tache -ErrorAction SilentlyContinue) { Stop-ScheduledTask $tache; Unregister-ScheduledTask $tache -Confirm:$false }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.ExecutablePath -like "$dest\*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep 2
# le lanceur s'arrete tout de suite quand "desactive" existe, apres avoir rendu la puce a Windows
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$dest\demarrer.ps1"
Set-Location $env:TEMP
Remove-Item $dest -Recurse -Force -ErrorAction SilentlyContinue
if (-not $garder_cles) { Remove-Item $data -Recurse -Force -ErrorAction SilentlyContinue }
'desinstalle : Bluetooth rendu a Windows'
