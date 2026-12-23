# ============================================================================
# Agent.ps1 - resident per-device agent for GameSaveP2PSync (REGISTRY model).
#   * Registers itself with the central registry (NAS) at startup, then
#     re-registers every 60s (heartbeat refreshes lastSeen + current IP).
#   * HTTP save server: /ping (open), /manifest, /file, /put (token-gated).
#     /put receives pushed save bytes (2026-12-23): sha-verified before write,
#     existing file backed up to state\backups\<ts>\<key>\<rel> before overwrite,
#     sender mtime kept, writes confined to the game's save root.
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
    if ($Code -eq 400) { $statusText = 'Bad Request' }
    if ($Code -eq 403) { $statusText = 'Forbidden' }
    if ($Code -eq 404) { $statusText = 'Not Found' }
    if ($Code -eq 405) { $statusText = 'Method Not Allowed' }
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
    # Accumulate RAW bytes until the header terminator CRLFCRLF; any body bytes
    # stay binary until Content-Length is known (POST /put support, 2026-12-23).
    $ms = New-Object System.IO.MemoryStream
    $headBytes = $null
    $bodyStart = 0
    while ($true) {
        $n = $stream.Read($buf, 0, $buf.Length)
        if ($n -le 0) { break }
        $ms.Write($buf, 0, $n)
        $acc = $ms.ToArray()
        for ($i = 0; $i -le $acc.Length - 4; $i++) {
            if ($acc[$i] -eq 13 -and $acc[$i+1] -eq 10 -and $acc[$i+2] -eq 13 -and $acc[$i+3] -eq 10) {
                $headBytes = $acc[0..($i + 3)]
                $bodyStart = $i + 4
                break
            }
        }
        if ($headBytes) { break }
        if ($ms.Length -gt 65536) { break }
    }
    if (-not $headBytes) { return }
    $headStr = [System.Text.Encoding]::ASCII.GetString($headBytes)
    $firstLine = ($headStr -split "`r`n")[0]
    if (-not $firstLine) { return }
    $parts = $firstLine.Split(' ')
    if ($parts.Length -lt 2) {
        Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('bad request'))
        return
    }
    $method = $parts[0]
    if ($method -ne 'GET' -and $method -ne 'POST') {
        Send-GssHttpResponse $stream 405 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('method not allowed'))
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

    if ($method -eq 'POST') {
        if ($path -ne '/put') {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('not found'))
            return
        }
        # ---- /put: receive pushed save bytes (token-gated above). Receiver-side
        # policy: sha-verify BEFORE touching disk; back up the existing file into
        # state\backups\<ts>\<key>\<rel> before overwriting (user requirement);
        # keep the sender's mtime; never write outside the game's save root.
        $clen = 0
        if ($hdrs.ContainsKey('content-length')) { [void][int]::TryParse($hdrs['content-length'], [ref]$clen) }
        $maxPut = 536870912
        if ($clen -le 0 -or $clen -gt $maxPut) {
            Send-GssHttpResponse $stream 400 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('bad or oversized body'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: content-length={0}" -f $clen) -Level 'WARN'
            return
        }
        $body = New-Object byte[] $clen
        # body bytes may already be buffered together with the headers (same TCP
        # segment), so drain them from the accumulator before reading the stream.
        $accAll = $ms.ToArray()
        $leftN = $accAll.Length - $bodyStart
        $gotN = 0
        if ($leftN -gt 0) {
            $take = [Math]::Min($leftN, $clen)
            [Array]::Copy($accAll, $bodyStart, $body, 0, $take)
            $gotN = $take
        }
        while ($gotN -lt $clen) {
            $n = $stream.Read($body, $gotN, $clen - $gotN)
            if ($n -le 0) { break }
            $gotN += $n
        }
        if ($gotN -ne $clen) {
            Send-GssHttpResponse $stream 400 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('short body'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: short body {0}/{1}" -f $gotN, $clen) -Level 'WARN'
            return
        }
        $key = [string]$q['key']; $rel = [string]$q['path']
        if (-not (Test-GssSafeRel -RelPath $rel)) {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('traversal blocked'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: unsafe rel: {0}" -f $rel) -Level 'WARN'
            return
        }
        $game = $null
        foreach ($g in $cfg.games) {
            if ($g.enabled -ne $false -and [string]$g.key -eq $key) { $game = $g; break }
        }
        if (-not $game) {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('unknown game key'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: unknown game key: {0}" -f $key) -Level 'WARN'
            return
        }
        $rootFull = [System.IO.Path]::GetFullPath([string]$game.savePath)
        if (-not $rootFull.EndsWith('\')) { $rootFull += '\' }
        $full = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($rootFull, $rel.Replace('/', '\')))
        if (-not $full.StartsWith($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            Send-GssHttpResponse $stream 404 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('traversal blocked'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: resolved outside root: {0}" -f $rel) -Level 'WARN'
            return
        }
        $swPut = [System.Diagnostics.Stopwatch]::StartNew()
        $gotSha = Get-GssSha256OfBytes -Bytes $body
        $expSha = ''
        if ($hdrs.ContainsKey('x-gss-sha256')) { $expSha = ([string]$hdrs['x-gss-sha256']).ToLower() }
        if ($expSha -and $expSha -ne $gotSha) {
            Send-GssHttpResponse $stream 400 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes('sha mismatch; not written'))
            Write-GssLog -StateDir $StateDir -Message ("put rejected: sha mismatch {0} :: {1} (exp={2} got={3})" -f $key, $rel, $expSha, $gotSha) -Level 'WARN'
            return
        }
        $dir = Split-Path -Parent $full
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        $tmp = $full + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
        [System.IO.File]::WriteAllBytes($tmp, $body)
        $backedUp = $false
        if (Test-Path -LiteralPath $full -PathType Leaf) {
            $zip = Backup-GssSaveRoot -Root ([string]$game.savePath) -StateDir $StateDir -Tag $key
            $backedUp = [bool]$zip
            Write-GssLog -StateDir $StateDir -Message ("BACKUP pre-put '{0}' overwrite '{1}' -> '{2}'" -f $key, $rel, $zip)
        }
        Move-Item -LiteralPath $tmp -Destination $full -Force
        if ($hdrs.ContainsKey('x-gss-mtime')) {
            try {
                $mt = ConvertFrom-GssUtc ([string]$hdrs['x-gss-mtime'])
                (Get-Item -LiteralPath $full).LastWriteTimeUtc = $mt
            } catch {
                Write-GssLog -StateDir $StateDir -Message ("put: could not preserve mtime for '{0}': {1}" -f $rel, $_.Exception.Message) -Level 'WARN'
            }
        }
        Write-GssLog -StateDir $StateDir -Message ("PUT received: {0} :: {1} ({2} bytes) backedUp={3} sha={4} -> {5} took={6}ms" -f $key, $rel, $clen, $backedUp, $gotSha.Substring(0, 12), $full, $swPut.ElapsedMilliseconds)
        Send-GssHttpResponse $stream 200 'text/plain' ([System.Text.Encoding]::UTF8.GetBytes($gotSha))
        return
    }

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