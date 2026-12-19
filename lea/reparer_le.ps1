# Repare les pilotes HID LE (souris, clavier) en echec sous la puce partagee.
# Ils echouent tant qu'ils n'ont jamais lu l'appareil par cette puce : on demande a Windows de s'y connecter
# en boucle (l'appareil se reveille quand on le bouge), puis on relance le pilote. Une fois suffit pour toujours.
param([int]$duree = 3600)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [type]$t, [int]$s) { $task = $asTask.MakeGenericMethod($t).Invoke($null, [object[]]@(,$op)); if ($task.Wait($s * 1000)) { $task.Result } else { $null } }
[void][Windows.Devices.Bluetooth.BluetoothLEDevice, Windows.Devices.Bluetooth, ContentType = WindowsRuntime]
[void][Windows.Devices.Bluetooth.GenericAttributeProfile.GattDeviceServicesResult, Windows.Devices.Bluetooth, ContentType = WindowsRuntime]
function Relancer($id) {
  Remove-Item "HKLM:\SYSTEM\CurrentControlSet\Enum\$id\Device Parameters\WudfDiagnostics\Restart" -ErrorAction SilentlyContinue
  pnputil /restart-device "$id" | Out-Null; Start-Sleep 3
  (Get-PnpDevice -InstanceId $id).Status
}
$fin = (Get-Date).AddSeconds($duree)
while ((Get-Date) -lt $fin) {
  $ko = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'BTHLEDEVICE\{00001812*' -and $_.Status -eq 'Error' })
  if (-not $ko) { 'aucun pilote HID LE en echec'; exit }
  foreach ($h in $ko) {
    if ($h.InstanceId -notmatch '_([0-9A-F]{12})\\') { continue }
    $adr = $Matches[1]
    $d = Await ([Windows.Devices.Bluetooth.BluetoothLEDevice]::FromBluetoothAddressAsync([Convert]::ToUInt64($adr, 16))) ([Windows.Devices.Bluetooth.BluetoothLEDevice]) 10
    if (-not $d) { continue }
    $r = Await ($d.GetGattServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.GenericAttributeProfile.GattDeviceServicesResult]) 12
    if ($r -and $r.Status -eq 'Success') {
      "$adr connecte ($($r.Services.Count) services), relance du pilote : $(Relancer $h.InstanceId)"
    }
    $d.Dispose()
  }
  Start-Sleep 1
}
