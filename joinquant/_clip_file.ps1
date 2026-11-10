$f = Get-ChildItem "C:\Users\user\Desktop" -Filter *.py | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Set-Clipboard -Path $f.FullName
$list = Get-Clipboard -Format FileDropList
foreach ($i in $list) { Write-Output ("file=" + $i.Name + " size=" + $i.Length) }
