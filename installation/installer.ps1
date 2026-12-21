# Installe LE Audio maison pour de bon (a lancer en administrateur).
# Programme : C:\Program Files\LE Audio maison (lecture seule pour les utilisateurs)
# Donnees   : C:\ProgramData\LE Audio maison (cles des Buds : SYSTEM et administrateurs seulement)
# Demarrage : tache "LE Audio maison" au lancement de Windows, compte SYSTEM, sans fenetre.
param([string]$source = (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)),
      [string]$python = '')
$ErrorActionPreference = 'Stop'
if (-not $python) {                      # le Python qui a servi a creer .venv (Python 3.13, ligne "home" de pyvenv.cfg)
  $python = ((Get-Content "$source\.venv\pyvenv.cfg" | Where-Object { $_ -like 'home*' }) -split '=', 2)[1].Trim() }
$dest = Join-Path $env:ProgramFiles 'LE Audio maison'
$data = Join-Path $env:ProgramData 'LE Audio maison'
$tache = 'LE Audio maison'
function Copier($de, $vers, [string[]]$exclure = @()) {
  $a = @($de, $vers, '/E', '/NFL', '/NDL', '/NJH', '/NJS', '/NP', '/R:1', '/W:1')
  if ($exclure) { $a += '/XD'; $a += $exclure }
  robocopy @a | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "copie impossible : $de" }
}

# 1. arreter une version deja installee
# arret propre d'abord : le programme deconnecte les Buds (sinon elles tardent a revenir), 8 s au plus
$enCours = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.ExecutablePath -like "$dest\*" }
if ($enCours) {
    Set-Content (Join-Path $env:ProgramData 'LE Audio maison\arreter') '1'
    for ($i = 0; $i -lt 16 -and (Get-Process -Id $enCours.ProcessId -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
}
if (Get-ScheduledTask $tache -ErrorAction SilentlyContinue) { Stop-ScheduledTask $tache -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.ExecutablePath -like "$dest\*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep 2

# 2. Python minimal (sans les 8 Go de bibliotheques du Python de l'utilisateur) + bibliotheques du programme
New-Item -ItemType Directory -Force "$dest\python\Lib\site-packages" | Out-Null
foreach ($f in 'python.exe', 'pythonw.exe', 'python3.dll', 'python313.dll', 'vcruntime140.dll', 'vcruntime140_1.dll', 'LICENSE.txt') { Copy-Item "$python\$f" "$dest\python\" -Force }
Copier "$python\DLLs" "$dest\python\DLLs"
Copier "$python\Lib" "$dest\python\Lib" @('site-packages', 'test', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', '__pycache__', 'lib2to3')
Copier "$source\.venv\Lib\site-packages" "$dest\python\Lib\site-packages" @('pip', '__pycache__')

# 3. le programme
New-Item -ItemType Directory -Force "$dest\lea", "$dest\lc3", "$dest\firmware", "$dest\pilote" | Out-Null
Get-ChildItem "$source\lea" -File | Where-Object { $_.Extension -in '.py', '.ps1' } | ForEach-Object { Copy-Item $_.FullName "$dest\lea\" -Force }
foreach ($f in 'lc3.dll', 'lc3.py', 'LICENSE') { Copy-Item "$source\lc3\$f" "$dest\lc3\" -Force }
Copy-Item "$source\firmware\*" "$dest\firmware\" -Force
foreach ($f in 'pilote.exe', 'lea-winusb.inf', 'lea-winusb.cat', 'lea-certificat.cer') { Copy-Item "$source\pilote\$f" "$dest\pilote\" -Force }
foreach ($f in 'demarrer.ps1', 'desinstaller.ps1') { Copy-Item "$source\installation\$f" "$dest\" -Force }
& "$dest\python\python.exe" -I -m compileall -q "$dest\lea" "$dest\lc3" "$dest\python\Lib" | Out-Null

# 4. donnees privees : cles des Buds, identite, journaux
New-Item -ItemType Directory -Force $data | Out-Null
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
foreach ($qui in 'S-1-5-18', 'S-1-5-32-544') {          # SYSTEM, Administrateurs
  $sid = New-Object System.Security.Principal.SecurityIdentifier $qui
  $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
}
Set-Acl $data $acl
New-Item -ItemType Directory -Force "$data\journaux" | Out-Null      # journaux lisibles par tous (aucune cle dedans)
$aj = Get-Acl "$data\journaux"
$aj.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-545'), 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
Set-Acl "$data\journaux" $aj
foreach ($f in 'cles.json', 'identite.bin') { if ((Test-Path "$source\$f") -and -not (Test-Path "$data\$f")) { Copy-Item "$source\$f" "$data\" } }
$puce = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_8087&PID_0032\*' -and $_.InstanceId -notlike '*\0001' } | Select-Object -First 1
if (-not $puce) { throw 'puce Bluetooth Intel introuvable' }
Set-Content "$data\puce.txt" $puce.InstanceId -Encoding ascii
Remove-Item "$data\desactive" -ErrorAction SilentlyContinue

# 5. la tache de demarrage
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$dest\demarrer.ps1`""
$quand = New-ScheduledTaskTrigger -AtStartup
$qui = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$reglages = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -Priority 4 -StartWhenAvailable
Register-ScheduledTask $tache -Action $action -Trigger $quand -Principal $qui -Settings $reglages `
  -Description 'LE Audio (son + micro sans coupure) pour les Buds, sur la puce Bluetooth Intel. Desinstaller : desinstaller.ps1 dans Program Files\LE Audio maison.' -Force | Out-Null
Start-ScheduledTask $tache
"installe : $dest ; donnees : $data ; puce : $($puce.InstanceId)"
