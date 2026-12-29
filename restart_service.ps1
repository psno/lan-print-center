Start-Sleep -Seconds 3
$log = 'C:\HermesPrintService\restart_result.txt'
('START ' + (Get-Date).ToString('o')) | Out-File -FilePath $log -Encoding ascii
Get-WmiObject Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*hermes_print_service.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
$free = $false
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Seconds 1
  $c = New-Object Net.Sockets.TcpClient
  try { $c.Connect('127.0.0.1',18081); $c.Close() } catch { $free = $true; break }
}
('PORT_FREE=' + $free) | Out-File -FilePath $log -Append -Encoding ascii
Start-Sleep -Seconds 2
schtasks /Run /TN HermesPrintService 2>&1 | Out-File -FilePath $log -Append -Encoding ascii
Start-Sleep -Seconds 5
$p = Get-WmiObject Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*hermes_print_service.py*' } | Select-Object -First 1
('RESULT pid=' + $p.ProcessId) | Out-File -FilePath $log -Append -Encoding ascii
