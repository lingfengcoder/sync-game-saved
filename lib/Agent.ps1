# ============================================================================
# Agent.ps1 - resident per-device agent for GameSaveP2PSync (REGISTRY model).
#   * Registers itself with the central registry (NAS) at startup, then
#     re-registers every 60s (heartbeat refreshes lastSeen + current IP).
#   * Read-only HTTP save server: /ping (open), /manifest, /file (token-gated).
#   * Only devices that registered with the registry are ever discovered and
#     synced; the shared token (X-Gss-Token) gates /manifest and /file so an
#     unauthorised client gets nothing even if it guesses the port.
# Started hidden by sync.ps1 (ensure-running) or manually. Config is re-read on
# every /manifest request (live edits apply). Runs until killed / logoff.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File Agent.ps1 `
#     -StateDir <dir> -ConfigPath <file> [-HttpPort N] [-BindIp ip]
# ============================================================================
param(
    [Parameter(Mandatory=$true)][string]$StateDir,
    [Parameter(Mandatory=$true)][string]$ConfigPath,
    [int]$HttpPort = 0,
    [string]$BindIp = ''
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Common.ps1')

$cfg = Get-GssConfig -ConfigPath $ConfigPath
$dev = Get-GssDevice -StateDir $StateDir

New-Item -ItemType Directory -Force -Path (Join-Path $StateDir 'logs') | Out-Null

# required config sections: fail loudly in the log instead of dying silently
if (-not $cfg.agent) {
    Write-GssLog -StateDir $StateDir -Message 'FATAL: config.json missing required "agent" section; exiting' -Level 'WARN'
    exit 1
}
if ($HttpPort -eq 0) { $HttpPort = [int]$cfg.agent.httpPort }
$bindIp = Resolve-GssBindIp -Prefer $BindIp

$regUrl   = [string]$cfg.registry.url
$regToken = [string]$cfg.registry.token
# Token used to gate inbound /manifest and /file (defaults to the registry token).
$agentToken = if ($cfg.agent.PSObject.Properties['token']) { [string]$cfg.agent.token } else { $regToken }

# ---- registry registration --------------------------------------------------
function Register-GssAgent {
    param([string]$RegUrl, [string]$Token, $Dev, [int]$HttpPort, [string]$BindIp, [string]$StateDir)
    if (-not $RegUrl) { return $false }
    try {
        $ep = Split-GssEndpoint -Url $RegUrl
        $dn = [System.Uri]::EscapeDataString([string]$Dev.deviceName)
        $target = "/register?deviceId=$($Dev.deviceId)&deviceName=$dn&host=$BindIp&httpPort=$HttpPort"
        $r = Invoke-GssHttpGet -PeerHost $ep.Host -Port $ep.Port -Target $target -Token $Token -TimeoutSec 8
        if ($r.code -eq 200) {
            Write-GssLog -StateDir $StateDir -Message "registered with registry $RegUrl (device $($Dev.deviceId))"
            return $true
        }
        Write-GssLog -StateDir $StateDir -Message ("registry rejected registration: HTTP {0}" -f $r.code) -Level 'WARN'
        return $false
    } catch {
        Write-GssLog -StateDir $StateDir -Message ("registry unreachable: " + $_.Exception.Message) -Level 'WARN'
        return $false
    }
}

# ---- minimal HTTP helpers ---------------------------------------------------
function Send-GssHttpResponse {
    param($Stream, [int]$Code, [string]$ContentType, [byte[]]$Body)
    $statusText = 'OK'
    if ($Code -eq 403) { $statusText = 'Forbidden' }
    if ($Code -eq 404) { $statusText = 'Not Found' }
    if ($Code -eq 500) { $statusText = 'Internal Server Error' }
    $head = "HTTP/1.1 $Code $statusText`r`nContent-Type: $ContentType`r`nContent-Length: $($Body.Length)`r`nConnection: close`r`n`r`n"
    $hb = [System.Text.Encoding]::ASCII.GetBytes($head)
    $Stream.Write($hb, 0, $hb.Length)
    if ($Body.Length -gt 0) { $Stream.Write($Body, 0, $Body.Length) }
    $Stream.Flush()
}

function Get-GssQuery {
    param([string]$Query)
    $q = @{}
    if (-not $Query) { return $q }
    foreach ($pair in $Query.Split('&')) {
        if (-not $pair) { continue }
        $idx = $pair.IndexOf('=')
        if ($idx -lt 0) { $q[$pair] = '' }
        else {
            $k = $pair.Substring(0, $idx)
            $v = [System.Uri]::UnescapeDataString($pair.Substring($idx + 1).Replace('+', ' '))
            $q[$k] = $v
        }
    }
    return $q
}

function Get-GssHeaders {
    param([string]$HeadStr)
    $h = @{}
    $lines = $HeadStr -split "`r`n"
    foreach ($ln in ($lines | Select-Object -Skip 1)) {
        if (-not $ln) { continue }
        $idx = $ln.IndexOf(':')
        if ($idx -lt 0) { continue }
        $k = $ln.Substring(0, $idx).Trim().ToLowerInvariant()
        $h[$k] = $ln.Substring($idx + 1).Trim()
    }
    return $h
}

function Serve-GssHttpRequest {
    param($Client, [string]$StateDir, [string]$ConfigPath, $Dev, [string]$AgentToken)
    $stream = $Client.GetStream()
    $stream.ReadTimeout = 5000
    $buf = New-Object byte[] 8192
    $headStr = ''
    while ($true) {
        $n = $stream.Read($buf, 0, $buf.Length)
        if ($n -le 0) { break }
        $headStr += [System.Text.Encoding]::ASCII.GetString($buf, 0, $n)
        if ($headStr.Contains("`r`n`r`n")) { break }
        if ($headStr.Length -gt 65536) { break }
    }
    $firstLine = ($headStr -split "`r`n")[0]
    if (-not $firstLine) { return }
    $parts = $firstLine.Split(' ')
    if ($parts.Length -lt 2 -or $parts[0] -ne 'GET') {
        Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('bad request'))
        return
    }
    $target = $parts[1]
    $qIdx = $target.IndexOf('?')
    $path = $target; $query = ''
    if ($qIdx -ge 0) { $path = $target.Substring(0, $qIdx); $query = $target.Substring($qIdx + 1) }
    $q = Get-GssQuery $query
    $hdrs = Get-GssHeaders $headStr

    if ($path -eq '/ping') {
        Send-GssHttpResponse $stream 200 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('pong'))
        return
    }

    # token gate for /manifest and /file (only when a token is configured)
    if ($AgentToken) {
        $got = ''
        if ($hdrs.ContainsKey('x-gss-token')) { $got = $hdrs['x-gss-token'] }
        if ($got -cne $AgentToken) {
            Send-GssHttpResponse $stream 403 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('forbidden: bad or missing token'))
            # 拒绝时记录双方令牌指纹（sha8，不记原文），两台日志一比即知谁不一致。2026-12-23。
            $sha = [System.Security.Cryptography.SHA256]::Create()
            $fp = ([BitConverter]::ToString($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($AgentToken)))).Replace('-', '').Substring(0, 8).ToLower()
            $gotfp = ''
            if ($got) { $gotfp = ([BitConverter]::ToString($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($got)))).Replace('-', '').Substring(0, 8).ToLower() }
            Write-GssLog -StateDir $StateDir -Message ("rejected {0}: bad/missing token (gate-sha8={1} got-sha8={2})" -f $path, $fp, $gotfp) -Level 'WARN'
            return
        }
    }

    $cfg = Get-GssConfig -ConfigPath $ConfigPath   # live re-read per request

    if ($path -eq '/manifest') {
        $games = @()
        foreach ($g in $cfg.games) {
            if ($g.enabled -eq $false) { continue }
            $files = Get-GssManifest -SaveRoot ([string]$g.savePath)
            $games += [PSCustomObject]@{ key = [string]$g.key; version = [string]$g.version; files = $files }
        }
        $manifest = [PSCustomObject]@{
            protocol   = 1
            deviceId   = $Dev.deviceId
            deviceName = $Dev.deviceName
            games      = $games
        }
        $json = $manifest | ConvertTo-Json -Depth 6 -Compress
        $body = [System.Text.Encoding]::UTF8.GetBytes($json)
        Send-GssHttpResponse $stream 200 'application/json' $body
        Write-GssLog -StateDir $StateDir -Message ("served manifest: games={0}" -f $games.Count)
        return
    }

    if ($path -eq '/file') {
        $key = [string]$q['key']; $rel = [string]$q['path']
        $game = $null
        foreach ($g in $cfg.games) {
            if ($g.enabled -ne $false -and [string]$g.key -eq $key) { $game = $g; break }
        }
        if (-not $game) {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('unknown game key'))
            return
        }
        $full = Resolve-GssSafeFile -Root ([string]$game.savePath) -RelPath $rel
        if (-not $full) {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('file not found or traversal blocked'))
            return
        }
        $bytes = [System.IO.File]::ReadAllBytes($full)
        Send-GssHttpResponse $stream 200 'application/octet-stream' $bytes
        Write-GssLog -StateDir $StateDir -Message ("served file: {0} :: {1} ({2} bytes)" -f $key, $rel, $bytes.Length)
        return
    }

    Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('not found'))
}

# ---- main loop --------------------------------------------------------------
try {
    Write-GssLog -StateDir $StateDir -Message ("agent starting: device={0} name={1} bind={2} http={3} registry={4} pid={5}" -f $dev.deviceId, $dev.deviceName, $bindIp, $HttpPort, $regUrl, $PID)

    $tcp = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Parse($bindIp), $HttpPort)
    $tcp.Start()

    # initial registration; heartbeat re-registers every 60s below
    $null = Register-GssAgent -RegUrl $regUrl -Token $regToken -Dev $dev -HttpPort $HttpPort -BindIp $bindIp -StateDir $StateDir
    $lastReg = Get-Date

    while ($true) {
        if (((Get-Date) - $lastReg).TotalSeconds -ge 60) {
            $null = Register-GssAgent -RegUrl $regUrl -Token $regToken -Dev $dev -HttpPort $HttpPort -BindIp $bindIp -StateDir $StateDir
            $lastReg = Get-Date
        }
        while ($tcp.Pending()) {
            $client = $tcp.AcceptTcpClient()
            try { Serve-GssHttpRequest $client $StateDir $ConfigPath $dev $agentToken }
            catch { }
            finally { $client.Close() }
        }
        Start-Sleep -Milliseconds 100
    }
}
catch {
    Write-GssLog -StateDir $StateDir -Message ("agent FATAL: " + $_.Exception.Message) -Level 'ERROR'
    exit 1
}
finally {
    try { if ($tcp) { $tcp.Stop() } } catch { }
}