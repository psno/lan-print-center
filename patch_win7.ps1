param([switch]$NoPause)
$ErrorActionPreference = 'Continue'
$ROLE = 'win7'
$EXPECT = 'YOUR_PRINTER_B'
$$KIT = Split-Path -Parent $MyInvocation.MyCommand.Path
$DST = 'C:\HermesPrintService'
$LOG = Join-Path $DST 'patch_8082.log'
function Write-Log($m) { $line = ('[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '] ' + $m); Write-Host $line; try { Add-Content -Path $LOG -Value $line -Encoding UTF8 } catch {} }
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Write-Host '需要管理员权限，正在请求提权...'
  try { Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File',('"' + $MyInvocation.MyCommand.Path + '"')) | Out-Null } catch { Write-Host ('提权失败: ' + $_.Exception.Message) }
  if (-not $NoPause) { Read-Host '按回车键关闭' }
  exit 1
}
Write-Log ('==== patch start role=' + $ROLE + ' kit=' + $KIT + ' ====')
if (-not (Test-Path $DST)) { New-Item -ItemType Directory -Path $DST | Out-Null; Write-Log ('created ' + $DST) }
if (-not (Test-Path (Join-Path $DST 'python.exe'))) { Copy-Item (Join-Path $KIT 'py38\*') $DST -Force -ErrorAction SilentlyContinue; Write-Log 'copied py38 runtime' }
$svc = Join-Path $DST 'hermes_print_service.py'
$bak = Join-Path $DST 'hermes_print_service.py.bak'
if ((Test-Path $svc) -and (-not (Test-Path $bak))) { Copy-Item $svc $bak -Force; Write-Log 'backed up original service.py' }
$v3 = Join-Path $KIT 'windows_service_win7.py'
foreach ($pair in @(@((Join-Path $KIT 'windows_gdi_print.py'), (Join-Path $DST 'hermes_gdi_print.py')), @($v3, $svc), @((Join-Path $KIT 'restart_service.ps1'), (Join-Path $DST 'restart_service.ps1')))) {
  if (Test-Path $pair[0]) { Copy-Item $pair[0] $pair[1] -Force; Write-Log ('copied ' + (Split-Path -Leaf $pair[0])) } else { Write-Log ('MISSING file: ' + $pair[0]) }
}
Write-Log 'stopping old HermesPrintService python...'
Get-WmiObject Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*hermes_print_service.py*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force } catch {} }
$free = $false
for ($i = 0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 500; $c = New-Object Net.Sockets.TcpClient; try { $c.Connect('127.0.0.1', 18081); $c.Close() } catch { $free = $true; break } }
Write-Log ('port 18081 free=' + $free)
Start-Sleep -Seconds 2
& schtasks /Run /TN HermesPrintService 2>&1 | Out-Null
Start-Sleep -Seconds 4
$p = Get-WmiObject Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*hermes_print_service.py*' } | Select-Object -First 1
if (-not $p) { Start-Process -FilePath (Join-Path $DST 'python.exe') -ArgumentList ('"' + $svc + '"') -WorkingDirectory $DST -WindowStyle Hidden; Write-Log 'started via Start-Process'; Start-Sleep -Seconds 4 } else { Write-Log ('started via schtasks pid=' + $p.ProcessId) }
$health = ''
try { $health = & (Join-Path $DST 'python.exe') -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:18081/health', timeout=5).read().decode())" 2>&1 | Out-String } catch { $health = 'ERR ' + $_.Exception.Message }
Write-Log ('health: ' + $health.Trim())
if ($health -match 'ok') { Write-Host ''; Write-Host '补丁完成，服务已启动。' } else { Write-Host ''; Write-Host ('健康检查失败，请查看 ' + $LOG) }
if (-not $NoPause) { Read-Host '按回车键关闭' }
