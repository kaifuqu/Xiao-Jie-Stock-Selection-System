# 一键安全重启 daemon（应用"只读连接并发修复"等需要重启才生效的变更）
# 流程：写人停标记 → 停 supervisor → 停 daemon → 删标记 → 启动 bat → 等 50s → 验证
$ErrorActionPreference = 'SilentlyContinue'
Set-Location D:\xiaojie

Write-Host '[1/5] 写入人停标记（防止自动拉起）...'
$stateDir = 'data\runtime\state'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$flag = Join-Path $stateDir 'user_manual_stop.json'
Set-Content -Encoding UTF8 -Path $flag -Value '{"reason":"clean_restart_apply_conn_fix","by":"restart_daemon_clean","pid":0,"epoch":0}'

Write-Host '[2/5] 停止 supervisor / daemon ...'
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'manual_supervisor|auto_sniper_daemon' }
$sup = $procs | Where-Object { $_.CommandLine -match 'manual_supervisor' }
$dm  = $procs | Where-Object { $_.CommandLine -match 'auto_sniper_daemon' }
foreach ($p in $sup) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
foreach ($p in $dm) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 3
$left = (Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'manual_supervisor|auto_sniper_daemon' } | Measure-Object).Count
Write-Host ("    剩余进程: " + $left + "（应为 0）")

Write-Host '[3/5] 删除人停标记并启动 daemon ...'
Remove-Item -Force -Path $flag
Start-Process -FilePath 'start_daemon_24x7.bat' -WorkingDirectory 'D:\xiaojie' -WindowStyle Minimized

Write-Host '[4/5] 等待 50s 让启动链完成 ...'
Start-Sleep -Seconds 50

Write-Host '[5/5] 验证：'
Write-Host '--- daemon.lock ---'
Get-Content 'data\runtime\state\daemon.lock'
Write-Host '--- sniper.log 最近 6 行 ---'
Get-Content 'data\runtime\sniper.log' -Tail 6 -Encoding UTF8
Write-Host ('--- 运行中进程数: ' + (Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'auto_sniper_daemon|manual_supervisor' } | Measure-Object).Count + '（正常=4，且仅 1 个持锁）')
Write-Host ''
Write-Host '完成。若 sniper.log 出现「auto_sniper_daemon 启动」且无报错，即修复已生效。'
