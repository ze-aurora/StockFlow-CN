$t = Get-Clipboard
Write-Output ('clip_len=' + $t.Length)
Write-Output ($t.Substring(0, [Math]::Min(80, $t.Length)))
