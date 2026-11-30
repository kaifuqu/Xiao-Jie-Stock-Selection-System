# net_split_route.ps1
# ─────────────────────────────────────────────────────────────────────────────
# 小杰系统 + Pi 节点 共存的分流路由维护脚本
#
# 背景：OpenVPN(pingfaren) 用 redirect-gateway 接管全流量（0.0.0.0/1 + 128.0.0.0/1 → 10.8.0.1），
#       让 Pi Node 出/入站固定用香港阿里云公网 IP —— 这层保持不动。
#       但国内数据源（Tushare/同花顺/东财/企微）与微信/QQ 绕道香港后严重劣化
#       （实测 Tushare 经 VPN 20s 超时，走本地网关 0.9s 成功）。
#
# 做法：不改 VPN 配置，只给「白名单目标」加更具体的直连路由，下一跳固定为本地宽带
#       网关（默认 172.16.100.1）。路由表最长前缀匹配：比 VPN 的 /1 半默认更具体 → 直连；
#       白名单之外的一切流量（Pi 节点等）继续走 VPN，出口 IP 不变。
#
# 硬约束（用户明确要求）：
#   · 局域网监控网卡 10.0.93.x（网关 10.0.93.1）绝不添加/删除任何路由。
#   · 只使用以太网 3 的网关 172.16.100.1 作为直连下一跳。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File net_split_route.ps1            # 应用（幂等）
#   powershell -ExecutionPolicy Bypass -File net_split_route.ps1 -Clean     # 撤销全部直连路由
#   powershell -ExecutionPolicy Bypass -File net_split_route.ps1 -Install   # 注册计划任务（开机 + 每 10 分钟）
#   powershell -ExecutionPolicy Bypass -File net_split_route.ps1 -Status    # 查看当前生效情况
# ─────────────────────────────────────────────────────────────────────────────
param(
    [string]$Gateway = '172.16.100.1',
    [switch]$Clean,
    [switch]$Install,
    [switch]$Status,
    [switch]$Quiet
)

$ErrorActionPreference = 'SilentlyContinue'

$StateDir  = 'D:\xiaojie\logs'
$StateFile = Join-Path $StateDir 'net_split_route_state.json'
$LogFile   = Join-Path $StateDir 'net_split_route.log'
$TaskName  = 'XiaoJie-NetSplitRoute'

# 安全护栏：这些网关属于 VPN / 监控网卡，永远不允许作为直连下一跳
$ForbiddenGateways = @('10.8.0.1', '10.0.93.1')

# ── 直连白名单 ────────────────────────────────────────────────────────────────
# 域名：每次运行动态解析，IP 漂移自动跟随
$Domains = @(
    # 选股系统数据源
    'api.waditu.com'            # Tushare
    'd.10jqka.com.cn'           # 同花顺
    'push2.eastmoney.com'       # 东财行情
    'quote.eastmoney.com'
    'www.eastmoney.com'
    'qt.gtimg.cn'               # 腾讯行情
    'qyapi.weixin.qq.com'       # 企业微信（系统推送）
    # 微信 / QQ 主力端点
    'wx.qq.com'
    'mp.weixin.qq.com'
    'dns.weixin.qq.com'
    'dns.weixin.qq.com.cn'
    'short.weixin.qq.com'
    'szshort.weixin.qq.com'
    'szextshort.weixin.qq.com'
    'szminorshort.weixin.qq.com'
    'hkminorshort.weixin.qq.com'
    'hkshort.weixin.qq.com'
    'hkshort6.weixin.qq.com'
    'long.weixin.qq.com'
    'szlong.weixin.qq.com'
    'szfile.weixin.qq.com'
    'res.wx.qq.com'
    'kf.qq.com'
    'im.qq.com'
    'ti.qq.com'
    'msfwifi.3g.qq.com'
    'configsvr.msf.3g.qq.com'
)

# 【Pi 硬约束 2026-11-23】曾用 43.128.0.0/10 等网段整体直连微信泳道，
# 实测 Pi 对等端大量落在 43.13x/43.15x/43.16x（阿里/腾讯云香港）——
# 整段直连会把 Pi 的出站流量劫持出 VPN，破坏「Pi 进出都必须走阿里云」的要求。
# 因此白名单只保留域名解析出的精确 /32，且每次同步都会与 Pi 对等端做冲突剔除。
$PiContainer = 'testnet2'
# Pi 节点端口段 31400–31409（十六进制 7AA8–7AB1）：入站出站、TCP/UDP 全覆盖。
# /proc/net/tcp 为十六进制大写端口。
$PiPortHexLo = 0x7AA8   # 31400
$PiPortHexHi = 0x7AB1   # 31409

# ── 工具函数 ─────────────────────────────────────────────────────────────────

function Write-Log([string]$Msg) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg
    if (-not $Quiet -or $Status) { Write-Host $line }
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Convert-PrefixToMask([int]$Prefix) {
    if ($Prefix -le 0)  { return '0.0.0.0' }
    if ($Prefix -ge 32) { return '255.255.255.255' }
    $bits = ('1' * $Prefix) + ('0' * (32 - $Prefix))
    $octs = @(0..3 | ForEach-Object { [Convert]::ToInt32($bits.Substring($_ * 8, 8), 2) })
    return ($octs -join '.')
}

function Resolve-WhitelistIps {
    $set = New-Object System.Collections.Generic.HashSet[string]
    foreach ($d in $Domains) {
        try {
            foreach ($a in [System.Net.Dns]::GetHostAddresses($d)) {
                if ($a.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
                    [void]$set.Add($a.ToString())
                }
            }
        } catch { Write-Log ("[WARN] 解析失败: {0}" -f $d) }
    }
    return $set
}

function Get-DesiredRoutes([System.Collections.Generic.HashSet[string]]$Ips) {
    $desired = New-Object System.Collections.Generic.List[object]
    foreach ($ip in $Ips) {
        $desired.Add([PSCustomObject]@{ Dest = $ip; Mask = '255.255.255.255'; Key = ($ip + '/32') })
    }
    return $desired
}

# 十六进制 IP → 点分十进制
#   /proc/net/tcp:  32 位小端字（如 C944DB08 → 08.DB.44.C9 → 8.219.68.201）
#   /proc/net/tcp6: 128 位；IPv4-mapped 形式 ...FFFF0000XXXXXXXX 的尾部为网络序字节
function Convert-HexIpToDotted([string]$hex) {
    if ($hex.Length -eq 8) {
        $b = @(
            [Convert]::ToInt32($hex.Substring(6, 2), 16),
            [Convert]::ToInt32($hex.Substring(4, 2), 16),
            [Convert]::ToInt32($hex.Substring(2, 2), 16),
            [Convert]::ToInt32($hex.Substring(0, 2), 16)
        )
        return ($b -join '.')
    }
    if ($hex.Length -eq 32 -and $hex -match '^0{16}[Ff]{4}0{4}([0-9A-Fa-f]{8})$') {
        $v4 = $Matches[1]
        $b = @(
            [Convert]::ToInt32($v4.Substring(0, 2), 16),
            [Convert]::ToInt32($v4.Substring(2, 2), 16),
            [Convert]::ToInt32($v4.Substring(4, 2), 16),
            [Convert]::ToInt32($v4.Substring(6, 2), 16)
        )
        return ($b -join '.')
    }
    return $null   # 纯 IPv6 无法用 /32 表达
}

# 读取 Pi 容器当前对等端 IP —— 覆盖端口段 31400–31409（TCP/UDP，入站/出站）
# 判定：本地端口或远端口落在段内即视为 Pi 连接，取远端对端 IP。
function Get-PiPeerIps {
    $set = New-Object System.Collections.Generic.HashSet[string]
    try {
        $raw = docker exec $PiContainer sh -c "cat /proc/net/tcp /proc/net/tcp6 /proc/net/udp /proc/net/udp6" 2>$null
        if (-not $raw) { return $set }
        foreach ($line in $raw) {
            $t = @(($line -split '\s+') | Where-Object { $_ })
            if ($t.Count -lt 4) { continue }
            if ($t[1] -eq 'local_address') { continue }
            $local = $t[1]; $remote = $t[2]
            if ($local -notmatch ':' -or $remote -notmatch ':') { continue }
            $lIp, $lPort = $local.Split(':')
            $rIp, $rPort = $remote.Split(':')
            $lPv = [Convert]::ToInt32($lPort, 16)
            $rPv = [Convert]::ToInt32($rPort, 16)
            $inRange = ($lPv -ge $PiPortHexLo -and $lPv -le $PiPortHexHi) -or
                       ($rPv -ge $PiPortHexLo -and $rPv -le $PiPortHexHi)
            if (-not $inRange) { continue }
            if ($rIp -match '^0+$') { continue }   # LISTEN 行，远端全零
            $ip = Convert-HexIpToDotted $rIp
            if ($ip -and $ip -ne '0.0.0.0' -and -not $ip.StartsWith('127.')) {
                [void]$set.Add($ip)
            }
        }
    } catch { Write-Log '[WARN] 读取 Pi 容器对等端失败（容器停止？）' }
    return $set
}

function Read-State {
    if (Test-Path $StateFile) {
        try {
            $obj = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
            return @($obj.entries)
        } catch { return @() }
    }
    return @()
}

function Save-State($Entries) {
    @{ entries = @($Entries) } | ConvertTo-Json -Depth 4 | Set-Content -Path $StateFile -Encoding UTF8
}

# 判断某条前缀当前是否已是「下一跳 = 本地宽带网关」的直连路由
function Test-RouteApplied([string]$Dest, [string]$Mask) {
    $cidr = $Dest + '/' + ([int](([System.Net.IPAddress]::Parse($Mask).GetAddressBytes() |
        ForEach-Object { [Convert]::ToString($_, 2).PadLeft(8, '0') }) -join '').TrimEnd('0').Length)
    return [bool](Get-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -ErrorAction SilentlyContinue |
                  Where-Object { $_.NextHop -eq $Gateway })
}

function Remove-ManagedRoute($Entry) {
    # 只删「下一跳是本地宽带网关」的路由，VPN 与监控网卡路由不会命中
    if (Test-RouteApplied $Entry.Dest $Entry.Mask) {
        route delete $Entry.Dest 2>&1 | Out-Null
        Write-Log ("[DEL] {0} (mask {1})" -f $Entry.Dest, $Entry.Mask)
    }
}

function Add-ManagedRoute($Entry) {
    if (Test-RouteApplied $Entry.Dest $Entry.Mask) { return $false }
    $out = route add $Entry.Dest mask $Entry.Mask $Gateway metric 1 2>&1
    if ($LASTEXITCODE -eq 0) {
        Write-Log ("[ADD] {0} mask {1} -> {2}" -f $Entry.Dest, $Entry.Mask, $Gateway)
        return $true
    }
    Write-Log ("[FAIL] add {0} mask {1}: {2}" -f $Entry.Dest, $Entry.Mask, ($out -join ' '))
    return $false
}

# ── 主流程 ───────────────────────────────────────────────────────────────────

if ($Install) {
    $self = $PSCommandPath
    $arg  = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$self`" -Quiet"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $rep = New-ScheduledTaskTrigger -Once -At (Get-Date) `
        -RepetitionInterval (New-TimeSpan -Minutes 10) `
        -RepetitionDuration (New-TimeSpan -Days 3650)
    $trigger.Repetition = $rep.Repetition
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings -Force | Out-Null
    Write-Log ("[OK] 已注册计划任务 {0}（开机 + 每 10 分钟自愈）" -f $TaskName)
    exit 0
}

# 护栏
if ($ForbiddenGateways -contains $Gateway) {
    Write-Log ("[ABORT] 网关 {0} 属于 VPN/监控网卡，禁止作为直连下一跳" -f $Gateway)
    exit 1
}

$oldState = Read-State

if ($Status) {
    $applied = @($oldState | Where-Object { Test-RouteApplied $_.Dest $_.Mask })
    Write-Log ("[STATUS] 记录 {0} 条，当前生效 {1} 条（下一跳 {2}）" -f $oldState.Count, $applied.Count, $Gateway)
    foreach ($e in $applied) { Write-Host ("   {0} / {1}" -f $e.Dest, $e.Mask) }
    exit 0
}

if ($Clean) {
    foreach ($e in $oldState) { Remove-ManagedRoute $e }
    Save-State @()
    Write-Log '[OK] 已撤销全部直连路由'
    exit 0
}

# 网关可用性校验：必须是本地宽带网卡（非 OpenVPN）的默认网关
$gwOk = Get-NetIPConfiguration -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPv4DefaultGateway.NextHop -eq $Gateway -and
            $_.InterfaceAlias -notmatch 'OpenVPN'
        }
if (-not $gwOk) {
    Write-Log ("[ABORT] 网关 {0} 不可达或不属于本地宽带网卡（VPN 断开/网卡变化？）" -f $Gateway)
    exit 1
}

$ips     = Resolve-WhitelistIps
$desired = Get-DesiredRoutes $ips

# ── Pi 护栏 ──────────────────────────────────────────────────────────────────
# Pi 的进出必须全程走阿里云。任何与 Pi 对等端重合的目标一律不提为直连。
# 对等端集合「累积」持久化：新对等端可能在两次同步之间出现，只看当前不够稳。
$PiPeerStateFile = Join-Path $StateDir 'pi_peer_ips.json'
$piPeers = New-Object System.Collections.Generic.HashSet[string]
if (Test-Path $PiPeerStateFile) {
    try { (Get-Content $PiPeerStateFile -Raw -Encoding UTF8 | ConvertFrom-Json).ips |
          ForEach-Object { if ($_) { [void]$piPeers.Add([string]$_) } } } catch {}
}
$nowPeers = Get-PiPeerIps
foreach ($p in $nowPeers) { [void]$piPeers.Add($p) }
if ($piPeers.Count -gt 0) {
    @{ ips = @($piPeers) } | ConvertTo-Json -Depth 3 | Set-Content -Path $PiPeerStateFile -Encoding UTF8
}

$blocked = @($desired | Where-Object { $piPeers.Contains($_.Dest) })
if ($blocked.Count -gt 0) {
    foreach ($e in $blocked) {
        Write-Log ("[PI-GUARD] 拒绝直连 {0}（是 Pi 对等端，必须走 VPN）" -f $e.Dest)
    }
    $desired = @($desired | Where-Object { -not $piPeers.Contains($_.Dest) })
}

$desiredKeys = @($desired | ForEach-Object { $_.Key })

# 清理已不在白名单（IP 漂移）的旧路由
foreach ($e in $oldState) {
    if ($desiredKeys -notcontains $e.Key) { Remove-ManagedRoute $e }
}

$added = 0
foreach ($e in $desired) {
    if (Add-ManagedRoute $e) { $added++ }
}
Write-Log ("[INFO] 本次新增 {0} 条路由" -f $added)

Save-State $desired
Write-Log ("[OK] 分流路由已同步：直连 {0} 条（/32），Pi 护栏剔除 {1} 条，Pi 对等端库 {2} 个" -f $desired.Count, $blocked.Count, $piPeers.Count)
