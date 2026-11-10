$p = 'D:\StockFlow\joinquant\small_cap.py'
$txt = [IO.File]::ReadAllText($p, [Text.Encoding]::UTF8)
Set-Clipboard -Value $txt
Write-Output ('chars=' + $txt.Length)
