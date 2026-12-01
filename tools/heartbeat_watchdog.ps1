# tools/heartbeat_watchdog.ps1 — U10 外部看门狗（2026-12-01）
#
# 【设计约束】与本应用完全无关：纯 PowerShell 原语（进程表 + 文件 mtime + HTTP），
# 不 import 应用代码、不碰应用内锁。应用挂了，这个照样工作。
#
# 【它检查什么（盘中 09:20–15:10）】
#   ① daemon 进程存在（python.exe 且命令行含 auto_sniper_daemon）
#   ② 主库 quant_data.duckdb 的 mtime 新鲜度（daemon 每 30 分钟 WAL checkpoint 会刷新；
#      StaleMin=40 分钟兜住一次漏拍）→ 进程活着但卡死也能抓到
#   ③ 失明区间记账：异常开始时开区间、恢复时闭区间，落 data/runtime/state/blind_intervals.json，
#      供后续统计把该区间 cohort 标记 contaminated（不进任何统计）。
#
# 【告警】直连企微 webhook（从 config.yaml 正则提取），30 分钟去重一次。
#
# 【注册（管理员 PowerShell 一次）】
#   schtasks /create /tn XiaoJieHeartbeatWatchdog /sc minute /mo 10 /f `
#     /tr "powershell -NoProfile -ExecutionPolicy Bypass -File D:\xiaojie\tools\heartbeat_watchdog.ps1"
#
# 【手动验证】powershell -File tools\heartbeat_watchdog.ps1 -DryRun

param(
  [switch]$DryRun,
  [int]$StaleMin = 40,
  [string]$DbPath    = "D:\xiaojie\data\quant_data.duckdb",
  [string]$StateDir  = "D:\xiaojie\data\runtime\state",
  [string]$ConfigPath = "D:\xiaojie\config.yaml"
)

$ErrorActionPreference = "Stop"
$now = Get-Date
$bjt = $now  # 服务器时区即北京时间
$blindPath = Join-Path $StateDir "blind_intervals.json"
$alertStatePath = Join-Path $StateDir "watchdog_last_alert.json"

function In-TradingWindow {
  if ($bjt.DayOfWeek -in @([DayOfWeek]::Saturday, [DayOfWeek]::Sunday)) { return $false }
  $t = $bjt.TimeOfDay
  return ($t -ge [TimeSpan]"09:20") -and ($t -le [TimeSpan]"15:10")
}

function Get-WebhookUrl {
  try {
    $m = Select-String -Path $ConfigPath -Pattern '^\s*wechat_webhook_url:\s*"?([^"\s#]+)"?' | Select-Object -First 1
    if ($m) { return $m.Matches[0].Groups[1].Value.Trim() }
  } catch {}
  return ""
}

function Read-BlindIntervals {
  try { return (Get-Content $blindPath -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return @() }
}

function Write-BlindIntervals($items) {
  $items | ConvertTo-Json -Depth 5 | Set-Content $blindPath -Encoding UTF8
}

function Send-Alert([string]$text) {
  if ($DryRun) { Write-Output "[DRYRUN-ALERT] $text"; return }
  try {
    $lastRaw = Get-Content $alertStatePath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($lastRaw) {
      $last = $lastRaw | ConvertFrom-Json
      if ($last.at) {
        $lastAt = [datetime]$last.at
        if (($bjt - $lastAt).TotalMinutes -lt 30) { Write-Output "告警去重窗口内，跳过推送"; return }
      }
    }
  } catch {}
  $url = Get-WebhookUrl
  if (-not $url) { Write-Output "未找到 webhook，仅本地告警"; }
  if ($url) {
    $body = @{ msgtype = "markdown"; markdown = @{ content = $text } } | ConvertTo-Json -Depth 4
    try { Invoke-RestMethod -Uri $url -Method Post -ContentType "application/json; charset=utf-8" -Body $body | Out-Null } catch { Write-Output "推送失败: $_" }
  }
  @{ at = $bjt.ToString("s") } | ConvertTo-Json | Set-Content $alertStatePath -Encoding UTF8
}

if (-not (In-TradingWindow)) { Write-Output "非盘中窗口，静默（$($bjt.ToString('u'))）"; exit 0 }

# ① 进程活着吗
$daemon = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -match 'auto_sniper_daemon' }
# ② 库文件新鲜吗（WAL checkpoint 周期性刷新 mtime）
$dbStale = $true
$dbAgeMin = 0
if (Test-Path $DbPath) {
  $dbAgeMin = ($bjt - (Get-Item $DbPath).LastWriteTime).TotalMinutes
  $dbStale = $dbAgeMin -gt $StaleMin
}

$healthy = ($daemon -and -not $dbStale)
$blind = @(Read-BlindIntervals)
$openIdx = -1
for ($i = 0; $i -lt $blind.Count; $i++) { if ($null -eq $blind[$i].end) { $openIdx = $i; break } }

if (-not $healthy) {
  $why = @()
  if (-not $daemon) { $why += "daemon 进程缺失" }
  if ($dbStale) { $why += "主库 $([math]::Round($dbAgeMin,0)) 分钟未刷新" }
  if ($openIdx -lt 0) { $blind += @{ start = $bjt.ToString("s"); end = $null; reason = ($why -join "；") }; Write-BlindIntervals $blind }
  Send-Alert ("## 模拟盘失明告警（外部看门狗）`n> " + ($why -join "；") + "`n> 已开失明区间，恢复后闭合；该区间 cohort 将被标记 contaminated。")
  Write-Output "UNHEALTHY: $($why -join '；')"
  exit 2
}

if ($openIdx -ge 0) {
  $blind[$openIdx].end = $bjt.ToString("s")
  Write-BlindIntervals $blind
  Send-Alert ("## 模拟盘恢复（外部看门狗）`n> 失明区间已闭合：$($blind[$openIdx].start) → $($blind[$openIdx].end)")
}
Write-Output "HEALTHY: daemon 进程在，库 mtime $([math]::Round($dbAgeMin,0)) 分钟内"
exit 0
