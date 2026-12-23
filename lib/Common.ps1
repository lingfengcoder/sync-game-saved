# ============================================================================
# Common.ps1 - shared helpers for GameSaveP2PSync (LAN decentralized save sync)
# Dot-source from Agent.ps1 / sync.ps1. Targets Windows PowerShell 5.1.
# No external dependencies; no network calls except where noted.
# ============================================================================

function Get-GssConfig {
    param([Parameter(Mandatory=$true)][string]$ConfigPath)
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "config not found: $ConfigPath"
    }
    $raw = [System.IO.File]::ReadAllText($ConfigPath, [System.Text.Encoding]::UTF8)
    return ($raw | ConvertFrom-Json)
}

function Get-GssDevice {
    param([Parameter(Mandatory=$true)][string]$StateDir)
    $devFile = Join-Path $StateDir 'device.json'
    if (Test-Path -LiteralPath $devFile) {
        try {
            $raw = [System.IO.File]::ReadAllText($devFile, [System.Text.Encoding]::UTF8)
            $d = $raw | ConvertFrom-Json
            if ($d.deviceId) { return $d }
        } catch { }
    }
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    $d = [PSCustomObject]@{
        deviceId   = ([guid]::NewGuid().ToString('N')).Substring(0, 16)
        deviceName = $env:COMPUTERNAME
        createdAt  = (Get-Date).ToUniversalTime().ToString('o')
    }
    $json = $d | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($devFile, $json, (New-Object System.Text.UTF8Encoding($false)))
    return $d
}

function Write-GssLog {
    param(
        [Parameter(Mandatory=$true)][string]$StateDir,
        [Parameter(Mandatory=$true)][string]$Message,
        [string]$Level = 'INFO'
    )
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'), $Level, $Message
    try {
        $logDir = Join-Path $StateDir 'logs'
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $logFile = Join-Path $logDir ('sync-{0}.log' -f (Get-Date -Format 'yyyyMMdd'))
        [System.IO.File]::AppendAllText($logFile, $line + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
    Write-Host $line
}

function Get-GssFileSha256 {
    param([Parameter(Mandatory=$true)][string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Get-GssSha256OfBytes {
    param([Parameter(Mandatory=$true)][byte[]]$Bytes)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $hash = $sha.ComputeHash($Bytes)
        return ([BitConverter]::ToString($hash)).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

# Build a file manifest for one save root.
# Returns an array of @{ rel; size; mtimeUtc; sha256 }; rel uses '/' separators.
function Get-GssManifest {
    param([Parameter(Mandatory=$true)][string]$SaveRoot)
    $items = New-Object System.Collections.ArrayList
    if (-not (Test-Path -LiteralPath $SaveRoot -PathType Container)) { return ,$items }
    $rootFull = [System.IO.Path]::GetFullPath($SaveRoot)
    if (-not $rootFull.EndsWith('\')) { $rootFull += '\' }
    Get-ChildItem -LiteralPath $SaveRoot -Recurse -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
        $full = [System.IO.Path]::GetFullPath($_.FullName)
        $rel = $full.Substring($rootFull.Length).Replace('\', '/')
        $null = $items.Add([PSCustomObject]@{
            rel      = $rel
            size     = [long]$_.Length
            mtimeUtc = $_.LastWriteTimeUtc.ToString('o')
            sha256   = (Get-GssFileSha256 -Path $_.FullName)
        })
    }
    return ,$items
}

# Parse an 'o'-format UTC timestamp robustly (preserves Kind=Utc).
function ConvertFrom-GssUtc {
    param([Parameter(Mandatory=$true)][string]$Stamp)
    return [datetime]::Parse($Stamp, $null, [System.Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
}

# ---- sync lock (one round per device at a time) -----------------------------
function Enter-GssLock {
    param([Parameter(Mandatory=$true)][string]$StateDir)
    $lockDir = Join-Path $StateDir 'lock'
    New-Item -ItemType Directory -Force -Path $lockDir | Out-Null
    $lockFile = Join-Path $lockDir 'sync.lock'
    if (Test-Path -LiteralPath $lockFile) {
        $steal = $false
        try {
            $raw = [System.IO.File]::ReadAllText($lockFile, [System.Text.Encoding]::UTF8)
            $old = $raw | ConvertFrom-Json
            $ageSec = ((Get-Date).ToUniversalTime() - [datetime]$old.utc).TotalSeconds
            if ($ageSec -ge 600) { $steal = $true }   # stale lock (>10 min) -> steal
        } catch { $steal = $true }
        if (-not $steal) { return $false }
    }
    $obj = @{ pid = $PID; machine = $env:COMPUTERNAME; utc = (Get-Date).ToUniversalTime().ToString('o') }
    [System.IO.File]::WriteAllText($lockFile, ($obj | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false)))
    return $true
}

function Exit-GssLock {
    param([Parameter(Mandatory=$true)][string]$StateDir)
    $lockFile = Join-Path $StateDir 'lock\sync.lock'
    if (Test-Path -LiteralPath $lockFile) {
        Remove-Item -LiteralPath $lockFile -Force -ErrorAction SilentlyContinue
    }
}

# ---- safe path resolution for HTTP /file serving (traversal guard) ----------
function Resolve-GssSafeFile {
    param(
        [Parameter(Mandatory=$true)][string]$Root,
        [Parameter(Mandatory=$true)][string]$RelPath
    )
    $rootFull = [System.IO.Path]::GetFullPath($Root)
    if (-not $rootFull.EndsWith('\')) { $rootFull += '\' }
    $relClean = $RelPath.Replace('/', '\')
    $full = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($rootFull, $relClean))
    if (-not $full.StartsWith($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) { return $null }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { return $null }
    return $full
}

# ---- lexical safety check for peer-supplied relative paths (write-side guard) --
# Rejects rooted paths, UNC, any ':' (drive letters / NTFS ADS) and '..' segments,
# so a hostile manifest can never write or back up outside the configured save root.
function Test-GssSafeRel {
    param([Parameter(Mandatory=$true)][AllowEmptyString()][string]$RelPath)
    if (-not $RelPath) { return $false }
    $r = $RelPath.Replace('/', '\')
    if ([System.IO.Path]::IsPathRooted($r)) { return $false }
    if ($r.Contains(':')) { return $false }
    foreach ($seg in ($r -split '\\')) { if ($seg -eq '..') { return $false } }
    return $true
}

# ---- minimal HTTP GET client (shared by sync.ps1 and Agent.ps1) -------------
# Sends an optional X-Gss-Token header. Returns @{ code; body(byte[]) }.
function Invoke-GssHttpGet {
    param(
        [Parameter(Mandatory=$true)][string]$PeerHost,
        [Parameter(Mandatory=$true)][int]$Port,
        [Parameter(Mandatory=$true)][string]$Target,
        [string]$Token = '',
        [int]$TimeoutSec = 15
    )
    $tcp = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $tcp.BeginConnect($PeerHost, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutSec * 1000)) {
            throw "connect timeout to ${PeerHost}:$Port"
        }
        $tcp.EndConnect($iar)
        $st = $tcp.GetStream()
        $st.ReadTimeout = $TimeoutSec * 1000
        $tokenHeader = ''
        if ($Token) { $tokenHeader = "X-Gss-Token: $Token`r`n" }
        $req = "GET $Target HTTP/1.1`r`nHost: ${PeerHost}:$Port`r`n$tokenHeader`r`nConnection: close`r`n`r`n"
        $rb = [System.Text.Encoding]::ASCII.GetBytes($req)
        $st.Write($rb, 0, $rb.Length)
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 65536
        while ($true) {
            $n = $st.Read($buf, 0, $buf.Length)
            if ($n -le 0) { break }
            $ms.Write($buf, 0, $n)
        }
        $all = $ms.ToArray()
        $sep = -1
        for ($i = 0; $i -le $all.Length - 4; $i++) {
            if ($all[$i] -eq 13 -and $all[$i+1] -eq 10 -and $all[$i+2] -eq 13 -and $all[$i+3] -eq 10) { $sep = $i + 4; break }
        }
        if ($sep -lt 0) { throw 'malformed HTTP response (no header terminator)' }
        $head = [System.Text.Encoding]::ASCII.GetString($all, 0, $sep - 4)
        $body = New-Object byte[] ($all.Length - $sep)
        [Array]::Copy($all, $sep, $body, 0, $body.Length)
        $statusLine = ($head -split "`r`n")[0]
        $sp = $statusLine.Split(' ')
        $code = 0
        if ($sp.Length -ge 2) { [void][int]::TryParse($sp[1], [ref]$code) }
        return [PSCustomObject]@{ code = $code; body = $body }
    } finally { $tcp.Close() }
}

# ---- minimal HTTP POST client (push phase; token + sha/mtime headers) ------------
# Same wire format as Invoke-GssHttpGet plus Content-Length and an optional body.
# Returns @{ code; body(byte[]) }. Added 2026-12-23 for the /put push phase.
function Invoke-GssHttpPost {
    param(
        [Parameter(Mandatory=$true)][string]$PeerHost,
        [Parameter(Mandatory=$true)][int]$Port,
        [Parameter(Mandatory=$true)][string]$Target,
        [byte[]]$Body = (New-Object byte[] 0),
        [string]$Token = '',
        [string]$Sha256 = '',
        [string]$MtimeUtc = '',
        [int]$TimeoutSec = 60
    )
    $tcp = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $tcp.BeginConnect($PeerHost, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutSec * 1000)) {
            throw "connect timeout to ${PeerHost}:$Port"
        }
        $tcp.EndConnect($iar)
        $st = $tcp.GetStream()
        $st.ReadTimeout = $TimeoutSec * 1000
        $st.WriteTimeout = $TimeoutSec * 1000
        $extra = ''
        if ($Token)    { $extra += "X-Gss-Token: $Token`r`n" }
        if ($Sha256)   { $extra += "X-Gss-Sha256: $Sha256`r`n" }
        if ($MtimeUtc) { $extra += "X-Gss-Mtime: $MtimeUtc`r`n" }
        $req = "POST $Target HTTP/1.1`r`nHost: ${PeerHost}:$Port`r`nConnection: close`r`nContent-Length: $($Body.Length)`r`n$extra`r`n"
        $rb = [System.Text.Encoding]::ASCII.GetBytes($req)
        $st.Write($rb, 0, $rb.Length)
        if ($Body.Length -gt 0) { $st.Write($Body, 0, $Body.Length) }
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 65536
        while ($true) {
            $n = $st.Read($buf, 0, $buf.Length)
            if ($n -le 0) { break }
            $ms.Write($buf, 0, $n)
        }
        $all = $ms.ToArray()
        $sep = -1
        for ($i = 0; $i -le $all.Length - 4; $i++) {
            if ($all[$i] -eq 13 -and $all[$i+1] -eq 10 -and $all[$i+2] -eq 13 -and $all[$i+3] -eq 10) { $sep = $i + 4; break }
        }
        if ($sep -lt 0) { throw 'malformed HTTP response (no header terminator)' }
        $head = [System.Text.Encoding]::ASCII.GetString($all, 0, $sep - 4)
        $body = New-Object byte[] ($all.Length - $sep)
        [Array]::Copy($all, $sep, $body, 0, $body.Length)
        $statusLine = ($head -split "`r`n")[0]
        $sp = $statusLine.Split(' ')
        $code = 0
        if ($sp.Length -ge 2) { [void][int]::TryParse($sp[1], [ref]$code) }
        return [PSCustomObject]@{ code = $code; body = $body }
    } finally { $tcp.Close() }
}

# ---- split a URL (http://host:port) into host + port for the HTTP client ----
function Split-GssEndpoint {
    param([Parameter(Mandatory=$true)][string]$Url)
    $u = [System.Uri]$Url
    return [PSCustomObject]@{ Host = $u.Host; Port = $u.Port }
}

# ---- resolve agent bind IP: explicit pin, else private (RFC1918) LAN, else any ----
function Resolve-GssBindIp {
    param([string]$Prefer = '')
    if ($Prefer) { return $Prefer }
    $addrs = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' })
    # Prefer any RFC1918 private address (covers home LAN and VPN/tunnel overlays alike);
    # pin a specific IP via config agent.bindIp when a machine has several NICs.
    $priv = $addrs | Where-Object {
        $_.IPAddress -match '^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)'
    } | Select-Object -First 1
    if ($priv) { return $priv.IPAddress }
    $first = $addrs | Select-Object -First 1
    if ($first) { return $first.IPAddress }
    return '127.0.0.1'
}

# 用户自定义备份（2026-12-23）：把存档整目录打成 zip，文件名带日期：
# <StateDir>/backups/<tag净化>_<yyyyMMdd-HHmmss>.zip；覆盖发生前调用，zip 恒为覆盖前整目录快照。
function Backup-GssSaveRoot {
    param([Parameter(Mandatory=$true)][string]$Root,
          [Parameter(Mandatory=$true)][string]$StateDir,
          [string]$Tag = 'save')
    if (-not (Test-Path -LiteralPath $Root -PathType Container)) { return  }
    $bakDir = Join-Path $StateDir 'backups'
    New-Item -ItemType Directory -Force -Path $bakDir | Out-Null
    $safeTag = ($Tag -replace '[^A-Za-z0-9._-]', '_')
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $zip = Join-Path $bakDir ('{0}_{1}.zip' -f $safeTag, $stamp)
    $n = 0
    while (Test-Path -LiteralPath $zip) { $n++; $zip = Join-Path $bakDir ('{0}_{1}-{2}.zip' -f $safeTag, $stamp, $n) }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory($Root, $zip)
    return $zip
}
