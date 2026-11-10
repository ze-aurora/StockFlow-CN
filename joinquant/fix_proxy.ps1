$ErrorActionPreference = "Continue"
$log = "D:\StockFlow\joinquant\fix_proxy.log"
Start-Transcript -Path $log -Append
$svc = "BaoKeMengHelperService"
Write-Output "== stop service =="
Stop-Service -Name $svc -Force
Start-Sleep -Seconds 2
Write-Output "== kill BaoKeMeng =="
Get-Process BaoKeMeng -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Output ("kill " + $_.Id)
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 3
Write-Output "== start service =="
Start-Service -Name $svc
Start-Sleep -Seconds 3
Write-Output "== start one client =="
$exe = "D:\新建文件夹 (2)\BaoKeMeng\BaoKeMeng.exe"
if (Test-Path $exe) {
    Start-Process -FilePath $exe -WorkingDirectory (Split-Path $exe)
} else {
    Write-Output "exe missing: $exe"
}
Start-Sleep -Seconds 15
Write-Output "== processes =="
Get-Process BaoKeMeng* -ErrorAction SilentlyContinue | Select-Object Id,ProcessName,StartTime,CPU | Format-Table -AutoSize | Out-String | Write-Output
Write-Output "== port 7892 =="
Get-NetTCPConnection -LocalPort 7892 -State Listen -ErrorAction SilentlyContinue | Select-Object LocalAddress,LocalPort,OwningProcess | Format-Table -AutoSize | Out-String | Write-Output
Stop-Transcript
