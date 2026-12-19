# Une seule fois, en administrateur : catalogue du pilote, certificat local, signature, cle secrete effacee.
# Le certificat n'est approuve que sur ce PC (Root + TrustedPublisher) : pas de mode test, pas de redemarrage.
$l = Split-Path -Parent $MyInvocation.MyCommand.Path
$k = Get-ChildItem 'C:\Program Files (x86)\Windows Kits\10\bin\10.*\x64\signtool.exe' | Sort-Object FullName | Select-Object -Last 1 | Split-Path
if (-not $k) { throw 'Windows SDK introuvable (signtool.exe, makecat.exe)' }
Push-Location $l; try { & "$k\makecat.exe" "$l\lea-winusb.cdf" | Out-Null } finally { Pop-Location }
$c = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=LE Audio maison (certificat local)' -CertStoreLocation Cert:\LocalMachine\My -NotAfter (Get-Date).AddYears(20) -HashAlgorithm sha256
& "$k\signtool.exe" sign /sm /s My /sha1 $c.Thumbprint /fd sha256 "$l\lea-winusb.cat"
Export-Certificate -Cert $c -FilePath "$l\lea-certificat.cer" | Out-Null
Import-Certificate -FilePath "$l\lea-certificat.cer" -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
Import-Certificate -FilePath "$l\lea-certificat.cer" -CertStoreLocation Cert:\LocalMachine\TrustedPublisher | Out-Null
Remove-Item "Cert:\LocalMachine\My\$($c.Thumbprint)" -DeleteKey
"empreinte $($c.Thumbprint)"
"cle secrete restante : $([bool](Get-ChildItem Cert:\LocalMachine\My | Where-Object Thumbprint -eq $c.Thumbprint))"
& "$k\signtool.exe" verify /pa "$l\lea-winusb.cat" | Select-Object -Last 2
