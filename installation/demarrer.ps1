# LE Audio maison : lance au demarrage de Windows (compte SYSTEM) par la tache "LE Audio maison".
# Donne la puce Bluetooth au programme, le fait tourner, le relance s'il s'arrete.
# S'il plante 3 fois en 10 minutes, la puce est rendue a Windows (Bluetooth normal, sans LE Audio) : jamais de PC sans Bluetooth.
$ici = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $env:ProgramData 'LE Audio maison'
$id = (Get-Content "$data\puce.txt" -ErrorAction Stop | Select-Object -First 1).Trim()
$log = "$data\journaux\demarrage.txt"
$services = 'Audiosrv','AudioEndpointBuilder','BTAGService','BthAvctpSvc'
function Ecrire($m) { "$(Get-Date -f 'dd/MM HH:mm:ss') $m" | Out-File $log -Append -Encoding utf8 }
function Service { (Get-PnpDeviceProperty -InstanceId $id -KeyName DEVPKEY_Device_Service -ErrorAction SilentlyContinue).Data }
function Etat { [int](Get-PnpDeviceProperty -InstanceId $id -KeyName DEVPKEY_Device_DevNodeStatus -ErrorAction SilentlyContinue).Data }
function Present { [bool](Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -eq $id -and $_.Status -eq 'OK' }) }
# Pendant un changement de pilote, les services qui tiennent la puce sont mis en pause, sinon Windows exige un redemarrage.
function Pause {
  foreach ($s in $services) {
    $v = Get-Service $s -ErrorAction SilentlyContinue
    if (-not $v -or $v.Status -eq 'Stopped') { continue }
    try { $v.Stop() } catch {}
    try { $v.WaitForStatus('Stopped', '00:00:08') } catch {
      $w = Get-CimInstance Win32_Service -Filter "Name='$s'"
      if ($w.ProcessId -and @(Get-CimInstance Win32_Service -Filter "ProcessId=$($w.ProcessId)").Count -eq 1) { Stop-Process -Id $w.ProcessId -Force }
    }
  }
  Start-Sleep 1
}
function Reprise { Start-Service AudioEndpointBuilder, Audiosrv, BTAGService, BthAvctpSvc -ErrorAction SilentlyContinue }
function Poser($inf, $nom) {
  Pause
  try {
    & "$ici\pilote\pilote.exe" poser $id $inf $nom | Out-Null
    if ((Etat) -band 0x100) {                                    # redemarrage demande : redetecter la puce a la place
      pnputil /remove-device "$id" | Out-Null
      for ($i = 0; $i -lt 5 -and -not (Present); $i++) { pnputil /scan-devices | Out-Null; Start-Sleep 2 }
    }
  } finally { Reprise }
}
function Rendre {
  # Plusieurs paquets Intel s'appellent ibtusb.inf (pas tous pour cette puce) : d'abord celui deja utilise
  # par la puce virtuelle (meme identifiants), puis tous les autres, jusqu'a ce que Windows reprenne la puce.
  $connus = @(Get-PnpDevice | Where-Object { $_.InstanceId -like 'USB\VID_8087&PID_0032\*' -and $_.InstanceId -ne $id } |
              ForEach-Object { (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName DEVPKEY_Device_DriverInfPath -ErrorAction SilentlyContinue).Data })
  $tous = @(Get-WindowsDriver -Online | Where-Object { $_.OriginalFileName -like '*\ibtusb.inf' } | Sort-Object Version -Descending | ForEach-Object { $_.Driver })
  foreach ($intel in ($connus + $tous | Where-Object { $_ } | Select-Object -Unique)) {
    Poser "C:\Windows\INF\$intel" 'Intel'
    if ((Service) -eq 'BTHUSB') { break }
  }
  Ecrire "puce rendue a Windows : $(Service) ($intel)"
}

if (Test-Path "$data\desactive") { Ecrire 'desactive : puce laissee a Windows'; if ((Service) -ne 'BTHUSB') { Rendre }; exit }
$echecs = New-Object System.Collections.Generic.List[datetime]
while ($true) {
  for ($i = 0; $i -lt 30 -and -not (Get-PnpDevice -InstanceId $id -ErrorAction SilentlyContinue); $i++) { Start-Sleep 2 }
  if ((Etat) -band 0x100) {                                  # "redemarrage necessaire" : on fait redetecter la puce, sans redemarrer le PC
    Pause
    try {
      pnputil /remove-device "$id" | Out-Null
      for ($i = 0; $i -lt 5 -and -not (Present); $i++) { pnputil /scan-devices | Out-Null; Start-Sleep 2 }
    } finally { Reprise }
    Ecrire ("puce redetectee : $(Service), etat 0x{0:X8}" -f (Etat))
  }
  if ((Service) -ne 'WinUSB') { Poser "$ici\pilote\lea-winusb.inf" 'LE Audio maison'; Ecrire ("puce prise : $(Service), etat 0x{0:X8}" -f (Etat)) }
  if ((Service) -eq 'WinUSB' -and -not ((Etat) -band 0x100)) {
    $env:LEA_DONNEES = $data; $env:LEA_JOURNAL = "$data\journaux\lea.txt"
    if (Test-Path "$data\tracer") { $env:LEA_TRACE = "$data\journaux\trace.txt" } else { Remove-Item Env:LEA_TRACE -ErrorAction SilentlyContinue }   # diagnostic
    $p = Start-Process "$ici\python\python.exe" -ArgumentList '-I', '-X', 'utf8', "`"$ici\lea\service.py`"" -WindowStyle Hidden -PassThru
    try { $p.PriorityClass = 'AboveNormal' } catch {}
    $p.WaitForExit()
    Ecrire "programme arrete (code $($p.ExitCode))"
  } else { Ecrire "Windows garde la puce ($(Service)), essai suivant dans 10 s" }
  if (Test-Path "$data\desactive") { Rendre; exit }
  $echecs.Add((Get-Date)); $echecs.RemoveAll({ param($d) $d -lt (Get-Date).AddMinutes(-10) }) | Out-Null
  if ($echecs.Count -ge 3) { Ecrire '3 arrets en 10 min : Bluetooth rendu a Windows (secours)'; Rendre; exit 1 }
  Start-Sleep 10
}
