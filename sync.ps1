# ============================================================================
# sync.ps1 - one-shot decentralized save-sync round (GameSaveP2PSync).
#
# Modes:
#   prelaunch : run before the game launches  -> pull others' newer saves in
#   postexit  : run after the game exits      -> wait for process exit, then sync
#   manual    : ad-hoc
#
# Model: registry-based PULL. Devices register themselves with a central
# registry (NAS); each round this script reads the registry to learn which
# OTHER devices are registered, exchanges manifests with them (shared-token
# gated), computes a deterministic per-file winner across {local + all
# reachable peers} (newest mtime wins; exact tie -> smallest deviceId wins, so
# every device converges to the same state), then downloads winners that are
# not local. Before overwriting a local file it is moved into
# state\backups\<timestamp>\<game>\<rel> (retention: keepPerFile). Files are
# SHA-256 verified after download; pulled files keep the remote mtime.
# No deletions are ever propagated (v1). Never syncs a game whose process runs.
# Only devices present in the registry are synced; the token gates manifest/file.
# ============================================================================
param(
    [ValidateSet('prelaunch','postexit','manual')]
    [string]$Mode = 'manual',
    [string]$StateDir = '',
    [string]$ConfigPath = '',
    [switch]$DryRun,
    [string]$PeerOverrideJson = '',
    [string]$PeerOverrideFile = '',
    [string]$RunId = ''
)
$ErrorActionPreference = 'Stop'
$roundStart = Get-Date

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
# 数据根默认=脚本自身目录下的 GameSaveP2PSyncData 子目录（产品路径由 GUI 显式传入，见 gui.py）。
$dataRoot = Join-Path $scriptDir 'GameSaveP2PSyncData'
if (-not $StateDir)   { $StateDir   = Join-Path $dataRoot 'state' }
if (-not $ConfigPath) { $ConfigPath = Join-Path $dataRoot 'config.json' }

. (Join-Path $scriptDir 'lib\Common.ps1')

$dev = Get-GssDevice -StateDir $StateDir
$cfg = Get-GssConfig -ConfigPath $ConfigPath
$token = [string]$cfg.registry.token

$summary = [PSCustomObject]@{
    ts        = (Get-Date).ToString('o')
    runId     = $RunId
    mode      = $Mode
    dryRun    = [bool]$DryRun
    device    = $dev.deviceName
    peersSeen = @()
    games     = @()
    pushed    = 0
    pushedFiles = @()
    errors    = @()
}

function Add-GssError {
    param($Summary, [string]$LogDir, [string]$Msg)
    $Summary.errors += $Msg
    Write-GssLog -StateDir $LogDir -Message ("ERROR: " + $Msg) -Level 'ERROR'
}

function Test-GssAgentPing {
    param([string]$H, [int]$P)
    try {
        $r = Invoke-GssHttpGet -PeerHost $H -Port $P -Target '/ping' -TimeoutSec 2
        return ($r.code -eq 200)
    } catch { return $false }
}

# ==========================================================================================
# 1. lock
# ==========================================================================================
if (-not (Enter-GssLock -StateDir $StateDir)) {
    Write-GssLog -StateDir $StateDir -Message 'another sync round holds a fresh lock; exiting' -Level 'WARN'
    exit 0
}

try {
# ==========================================================================================
# 2. postexit: wait for configured game processes to exit (saves may still flush)
# ==========================================================================================
$enabledGames = @($cfg.games | Where-Object { $_.enabled -ne $false })
$procNames = @($enabledGames | ForEach-Object { [string]$_.processName } | Where-Object { $_ })
if ($Mode -eq 'postexit' -and $procNames.Count -gt 0) {
    $waitEnd = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $waitEnd) {
        $stillRunning = @($procNames | Where-Object { Get-Process -Name $_ -ErrorAction SilentlyContinue })
        if ($stillRunning.Count -eq 0) { break }
        Start-Sleep -Milliseconds 500
    }
    $stillRunning = @($procNames | Where-Object { Get-Process -Name $_ -ErrorAction SilentlyContinue })
    if ($stillRunning.Count -gt 0) {
        Write-GssLog -StateDir $StateDir -Message ("game process(s) still running after 20s wait: " + ($stillRunning -join ',')) -Level 'WARN'
    }
}

# ==========================================================================================
# 3. ensure local agent is running (file server; registers itself with registry)
# ==========================================================================================
$httpPort = [int]$cfg.agent.httpPort
$bindIp   = Resolve-GssBindIp -Prefer ([string]$cfg.agent.bindIp)

if (-not (Test-GssAgentPing -H $bindIp -P $httpPort)) {
    Write-GssLog -StateDir $StateDir -Message 'agent not responding; starting hidden agent process'
    $agentScript = Join-Path $scriptDir 'lib\Agent.ps1'
    $agentArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File', $agentScript,
                   '-StateDir', $StateDir, '-ConfigPath', $ConfigPath,
                   '-HttpPort', [string]$httpPort, '-BindIp', $bindIp)
    Start-Process -FilePath 'powershell.exe' -ArgumentList $agentArgs -WindowStyle Hidden
    $waitEnd = (Get-Date).AddSeconds(10)
    while ((Get-Date) -lt $waitEnd) {
        Start-Sleep -Milliseconds 500
        if (Test-GssAgentPing -H $bindIp -P $httpPort) { break }
    }
    if (-not (Test-GssAgentPing -H $bindIp -P $httpPort)) {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg 'local agent failed to start; this round can only serve as a client'
    }
}

# ==========================================================================================
# 4. build local manifests (skip games whose process runs or whose savePath is absent)
# ==========================================================================================
$localGames = @()
foreach ($g in $enabledGames) {
    $pname = [string]$g.processName
    if ($pname -and (Get-Process -Name $pname -ErrorAction SilentlyContinue)) {
        Write-GssLog -StateDir $StateDir -Message ("SKIP game '{0}': process '{1}' is running" -f $g.key, $pname) -Level 'WARN'
        continue
    }
    if (-not (Test-Path -LiteralPath ([string]$g.savePath) -PathType Container)) {
        Write-GssLog -StateDir $StateDir -Message ("SKIP game '{0}': savePath missing: {1}" -f $g.key, $g.savePath) -Level 'WARN'
        continue
    }
    $manifest = Get-GssManifest -SaveRoot ([string]$g.savePath)
    $localGames += [PSCustomObject]@{
        key      = [string]$g.key
        version  = [string]$g.version
        savePath = [string]$g.savePath
        files    = $manifest
    }
}
if ($localGames.Count -eq 0) {
    Write-GssLog -StateDir $StateDir -Message 'no syncable games (all skipped); round ends'
}

# ==========================================================================================
# 5. discover peers (registry model: only devices registered with the registry)
# ==========================================================================================
$peers = @()   # @{ deviceId; deviceName; host; httpPort }
if ($PeerOverrideFile -and (Test-Path -LiteralPath $PeerOverrideFile)) {
    $PeerOverrideJson = Get-Content -Raw -LiteralPath $PeerOverrideFile
}
if ($PeerOverrideJson) {
    $peers = @(($PeerOverrideJson | ConvertFrom-Json) | ForEach-Object {
        [PSCustomObject]@{ deviceId = [string]$_.deviceId; deviceName = [string]$_.deviceName; host = [string]$_.host; httpPort = [int]$_.httpPort }
    } | Where-Object { $_.deviceId -ne $dev.deviceId })
    Write-GssLog -StateDir $StateDir -Message ("discovery=override peers={0}" -f $peers.Count)
}
elseif ([string]$cfg.registry.url) {
    try {
        $ep = Split-GssEndpoint -Url ([string]$cfg.registry.url)
        $target = "/peers?exclude=$($dev.deviceId)"
        $r = Invoke-GssHttpGet -PeerHost $ep.Host -Port $ep.Port -Target $target -Token $token -TimeoutSec 10
        if ($r.code -ne 200) {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("registry /peers HTTP {0}" -f $r.code)
        } else {
            $pj = [System.Text.Encoding]::UTF8.GetString($r.body) | ConvertFrom-Json
            $peers = @(@($pj.peers) | ForEach-Object {
                [PSCustomObject]@{ deviceId = [string]$_.deviceId; deviceName = [string]$_.deviceName; host = [string]$_.host; httpPort = [int]$_.httpPort }
            } | Where-Object { $_.deviceId -and $_.deviceId -ne $dev.deviceId -and $_.host })
        }
    } catch {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg ("registry unreachable: " + $_.Exception.Message)
    }
    Write-GssLog -StateDir $StateDir -Message ("discovery=registry peers={0}" -f $peers.Count)
}
else {
    Write-GssLog -StateDir $StateDir -Message 'no registry.url configured and no peer override; nothing to sync' -Level 'WARN'
}
$peers = @($peers | Group-Object deviceId | ForEach-Object { $_.Group[0] })
$summary.peersSeen = @($peers | ForEach-Object { [PSCustomObject]@{ deviceId = $_.deviceId; name = $_.deviceName; host = $_.host } })

# ==========================================================================================
# 6. fetch peer manifests (collect reachable peers only; token-gated)
# ==========================================================================================
$peerManifests = @()   # @{ peer; remote }
# 2026-12-23: per-peer round result -> PEER-RESULT OK/NOT-OK breakdown in log.
$peerResult = @{}
foreach ($peer in $peers) {
    $peerResult[$peer.deviceId] = @{ name = [string]$peer.deviceName; ok = $false; reason = ''; pulled = 0; pushed = 0 }
}
foreach ($peer in $peers) {
    try {
        $resp = Invoke-GssHttpGet -PeerHost $peer.host -Port $peer.httpPort -Target '/manifest' -Token $token -TimeoutSec 15
        if ($resp.code -ne 200) {
            $hint = ''
            if ($resp.code -eq 403) {
                $hint = '（令牌不一致：核对两台 registry 令牌完全相同、单行无空白/URL）'
            }
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("peer {0}: manifest HTTP {1}{2}" -f $peer.deviceName, $resp.code, $hint)
            $peerResult[$peer.deviceId].reason = ('manifest HTTP {0}' -f $resp.code)
            continue
        }
        $remote = [System.Text.Encoding]::UTF8.GetString($resp.body) | ConvertFrom-Json
        if ([int]$remote.protocol -ne 1) {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("peer {0}: unsupported protocol {1}" -f $peer.deviceName, $remote.protocol)
            $peerResult[$peer.deviceId].reason = ('unsupported protocol {0}' -f $remote.protocol)
            continue
        }
        # m-4 hardening: the manifest must come from the device the registry says owns it
        if ([string]$remote.deviceId -and [string]$remote.deviceId -ne $peer.deviceId) {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("peer {0}: manifest deviceId mismatch ({1} != {2}); ignored" -f $peer.deviceName, $remote.deviceId, $peer.deviceId)
            $peerResult[$peer.deviceId].reason = ('deviceId mismatch (live {0} != registry {1})' -f $remote.deviceId, $peer.deviceId)
            continue
        }
        $peerResult[$peer.deviceId].ok = $true
        $peerManifests += [PSCustomObject]@{ peer = $peer; remote = $remote }
        Write-GssLog -StateDir $StateDir -Message ("peer {0} ({1}) manifest OK: games={2}" -f $peer.deviceName, $peer.host, @($remote.games).Count)
    } catch {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg ("peer {0} unreachable: {1}" -f $peer.deviceName, $_.Exception.Message)
        $peerResult[$peer.deviceId].reason = ('unreachable: ' + $_.Exception.Message)
    }
}

# ==========================================================================================
# 7. merge plan: per (game, rel) pick the deterministic winner across all candidates
# ==========================================================================================
$ts = Get-Date -Format 'yyyyMMdd-HHmmss'
$actions = @()   # @{ game; rel; winnerPeer; reason; rf }
foreach ($lg in $localGames) {
    # candidates: local + every reachable peer that has the SAME game key AND version
    $candidates = @()
    foreach ($lf in $lg.files) {
        $candidates += [PSCustomObject]@{
            deviceId = $dev.deviceId; deviceName = $dev.deviceName
            host = ''; httpPort = 0; isLocal = $true
            rel = [string]$lf.rel; size = $lf.size; mtimeUtc = [string]$lf.mtimeUtc; sha256 = [string]$lf.sha256
        }
    }
    $versionSkipped = @()
    foreach ($pm in $peerManifests) {
        $rg = @($pm.remote.games | Where-Object { [string]$_.key -eq $lg.key }) | Select-Object -First 1
        if (-not $rg) { continue }   # peer does not have this game
        if ([string]$rg.version -ne $lg.version) {
            $versionSkipped += ("{0}({1})" -f $pm.peer.deviceName, $rg.version)
            continue
        }
        foreach ($rf in $rg.files) {
            # drop hostile/unsafe rels before they can take part in the merge
            if (-not (Test-GssSafeRel -RelPath ([string]$rf.rel))) {
                Write-GssLog -StateDir $StateDir -Message ("IGNORED unsafe rel from peer {0}: {1}" -f $pm.peer.deviceName, $rf.rel) -Level 'WARN'
                continue
            }
            $candidates += [PSCustomObject]@{
                deviceId = $pm.peer.deviceId; deviceName = $pm.peer.deviceName
                host = $pm.peer.host; httpPort = $pm.peer.httpPort; isLocal = $false
                rel = [string]$rf.rel; size = $rf.size; mtimeUtc = [string]$rf.mtimeUtc; sha256 = [string]$rf.sha256
            }
        }
    }
    if ($versionSkipped.Count -gt 0) {
        Write-GssLog -StateDir $StateDir -Message ("SKIP game '{0}' for peers with version mismatch: {1} (local '{2}')" -f $lg.key, ($versionSkipped -join ','), $lg.version) -Level 'WARN'
    }

    # group candidates by rel; winner = newest mtime, exact tie -> smallest deviceId
    $byRel = @{}
    foreach ($c in $candidates) {
        if (-not $byRel.ContainsKey($c.rel)) { $byRel[$c.rel] = @() }
        $byRel[$c.rel] += $c
    }
    foreach ($rel in $byRel.Keys) {
        $group = @($byRel[$rel])
        $winner = $group |
            Sort-Object @{ E = { ConvertFrom-GssUtc $_.mtimeUtc }; Descending = $true },
                        @{ E = { $_.deviceId };                          Descending = $false } |
            Select-Object -First 1
        $localCopies = @($group | Where-Object { $_.isLocal })
        # local already holds the winning content (same sha) -> nothing to do.
        # Covers "identical everywhere" and "local is the winner" alike. A file
        # that exists ONLY on a peer has no local copy, so it is NOT skipped here
        # and gets pulled as a 'new' file (this was the single-copy bug).
        if (@($localCopies | Where-Object { $_.sha256 -eq $winner.sha256 }).Count -gt 0) { continue }
        if ($winner.isLocal) { continue }      # local already holds the winning version
        $hasLocalCopy = $localCopies.Count -gt 0
        $reason = if ($hasLocalCopy) { 'overwrite' } else { 'new' }
        $actions += [PSCustomObject]@{
            gameKey = $lg.key; savePath = $lg.savePath
            rel = $rel; winner = $winner; reason = $reason; localSize = $(if ($hasLocalCopy) { $localCopies[0].size } else { 0 })
        }
    }
}

# ==========================================================================================
# 8. apply actions (download -> verify -> backup local -> replace -> keep remote mtime)
# ==========================================================================================
$keep = 10
if ($cfg.backup -and $cfg.backup.PSObject.Properties['keepPerFile']) { $keep = [int]$cfg.backup.keepPerFile }
$tmpDir = Join-Path $StateDir 'tmp'
New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null

$stats = @{}
$zipped = @{}
foreach ($a in $actions) {
    # C-1 hardening: never write outside the save root, no matter what a peer's
    # manifest claims (path traversal / rooted paths / drive letters / ADS rejected).
    if (-not (Test-GssSafeRel -RelPath $a.rel)) {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg ("rejected unsafe relative path from {0}: {1}" -f $a.winner.deviceName, $a.rel)
        continue
    }
    $statKey = '{0}|{1}' -f $a.gameKey, $a.winner.deviceName
    if (-not $stats.ContainsKey($statKey)) { $stats[$statKey] = @{ pulled = 0; backedUp = 0; pushed = 0 } }

    $desc = '{0} {1} :: {2} <- {3} ({4} bytes)' -f $a.reason, $a.gameKey, $a.rel, $a.winner.deviceName, $a.winner.size
    if ($DryRun) {
        Write-GssLog -StateDir $StateDir -Message ("DRYRUN would " + $desc)
        continue
    }

    $tmpFile = Join-Path $tmpDir ('{0}_{1}' -f $dev.deviceId, ([guid]::NewGuid().ToString('N')))
    try {
        $encRel = [System.Uri]::EscapeDataString($a.rel)
        $fresp = Invoke-GssHttpGet -PeerHost $a.winner.host -Port $a.winner.httpPort -Target ("/file?key={0}&path={1}" -f $a.gameKey, $encRel) -Token $token -TimeoutSec 60
        if ($fresp.code -ne 200) {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("pull failed {0} from {1}: HTTP {2}" -f $a.rel, $a.winner.deviceName, $fresp.code)
            $pr = $peerResult[$a.winner.deviceId]
            if (-not $pr.reason) { $pr.reason = ('pull failed {0}: HTTP {1}' -f $a.rel, $fresp.code) }
            continue
        }
        $gotSha = Get-GssSha256OfBytes -Bytes $fresp.body
        if ($gotSha -ne $a.winner.sha256) {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("SHA-256 mismatch pulling '{0}' from {1}; local untouched" -f $a.rel, $a.winner.deviceName)
            $pr = $peerResult[$a.winner.deviceId]
            if (-not $pr.reason) { $pr.reason = ('sha mismatch pulling {0}' -f $a.rel) }
            continue
        }
        [System.IO.File]::WriteAllBytes($tmpFile, $fresp.body)

        $target = [System.IO.Path]::Combine($a.savePath, $a.rel.Replace('/', '\'))
        $targetDir = Split-Path -Parent $target
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null

        if (Test-Path -LiteralPath $target -PathType Leaf) {
            # 用户口径（2026-12-23）：备份=存档整目录打 zip、文件名带日期；每游戏每轮只 zip 一次（覆盖前快照）。
            if (-not $zipped.ContainsKey($a.gameKey)) {
                $zip = Backup-GssSaveRoot -Root ([string]$a.savePath) -StateDir $StateDir -Tag $a.gameKey
                $zipped[$a.gameKey] = $true
                Write-GssLog -StateDir $StateDir -Message ("BACKUP pre-pull '{0}' -> '{1}'" -f $a.gameKey, $zip)
            }
            $stats[$statKey].backedUp++
        }

        Move-Item -LiteralPath $tmpFile -Destination $target -Force
        # keep the remote mtime so future rounds compare against the true save time
        try {
            $mt = ConvertFrom-GssUtc $a.winner.mtimeUtc
            $fi = Get-Item -LiteralPath $target
            $fi.LastWriteTimeUtc = $mt
        } catch {
            Write-GssLog -StateDir $StateDir -Message ("could not preserve mtime for '{0}': {1}" -f $a.rel, $_.Exception.Message) -Level 'WARN'
        }
        $stats[$statKey].pulled++
        $peerResult[$a.winner.deviceId].pulled++
        Write-GssLog -StateDir $StateDir -Message ("PULLED " + $desc + " sha=" + $a.winner.sha256.Substring(0, 12))
    }
    catch {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg ("pull error {0} from {1}: {2}" -f $a.rel, $a.winner.deviceName, $_.Exception.Message)
        $pr = $peerResult[$a.winner.deviceId]
        if (-not $pr.reason) { $pr.reason = ('pull error {0}: {1}' -f $a.rel, $_.Exception.Message) }
    }
    finally {
        if (Test-Path -LiteralPath $tmpFile) { Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue }
    }
}

foreach ($k in $stats.Keys) {
    $parts = $k.Split('|')
    $summary.games += [PSCustomObject]@{
        peer = $parts[1]; key = $parts[0]
        pulled = $stats[$k].pulled; backedUp = $stats[$k].backedUp; pushed = $stats[$k].pushed
    }
}

# ==========================================================================================
# 8.5 push (v1, 2026-12-23): send locally-newer / locally-only files to reachable peers.
#     The receiver's agent (/put) sha-verifies the body, backs up the existing file
#     before overwriting, and keeps our mtime. Peer-newer files are skipped here
#     (the pull path owns them); version gate + safe-rel checks mirror the pull path.
# ==========================================================================================
$pushActions = @()
foreach ($lg in $localGames) {
    foreach ($pm in $peerManifests) {
        $rg = @($pm.remote.games | Where-Object { [string]$_.key -eq $lg.key }) | Select-Object -First 1
        if (-not $rg) { continue }                              # peer lacks this game entirely
        if ([string]$rg.version -ne $lg.version) { continue }   # version gate, same rule as pull
        $peerByRel = @{}
        foreach ($rf in @($rg.files)) { $peerByRel[[string]$rf.rel] = $rf }
        foreach ($lf in @($lg.files)) {
            $rel = [string]$lf.rel
            if (-not (Test-GssSafeRel -RelPath $rel)) { continue }
            $rf = $null
            if ($peerByRel.ContainsKey($rel)) { $rf = $peerByRel[$rel] }
            if ($rf -and [string]$rf.sha256 -eq [string]$lf.sha256) { continue }   # identical on both
            if ($rf -and (ConvertFrom-GssUtc ([string]$rf.mtimeUtc)) -gt (ConvertFrom-GssUtc ([string]$lf.mtimeUtc))) { continue }  # peer newer: pull owns it
            $pushActions += [PSCustomObject]@{
                gameKey = $lg.key; savePath = $lg.savePath; rel = $rel
                size = $lf.size; sha256 = [string]$lf.sha256; mtimeUtc = [string]$lf.mtimeUtc
                peer = $pm.peer
            }
        }
    }
}
$totalPushed = 0
foreach ($pa in $pushActions) {
    $desc = 'push {0} :: {1} -> {2} ({3} bytes)' -f $pa.gameKey, $pa.rel, $pa.peer.deviceName, $pa.size
    if ($DryRun) {
        Write-GssLog -StateDir $StateDir -Message ("DRYRUN would " + $desc)
        continue
    }
    $srcFile = [System.IO.Path]::Combine($pa.savePath, $pa.rel.Replace('/', '\'))
    try {
        $bytes = [System.IO.File]::ReadAllBytes($srcFile)
        $encRel = [System.Uri]::EscapeDataString($pa.rel)
        $presp = Invoke-GssHttpPost -PeerHost $pa.peer.host -Port $pa.peer.httpPort `
            -Target ("/put?key={0}&path={1}" -f $pa.gameKey, $encRel) -Body $bytes -Token $token `
            -Sha256 $pa.sha256 -MtimeUtc $pa.mtimeUtc -TimeoutSec 120
        $respSha = [System.Text.Encoding]::UTF8.GetString($presp.body).Trim()
        if ($presp.code -eq 200 -and $respSha -eq $pa.sha256) {
            $totalPushed++
            $peerResult[$pa.peer.deviceId].pushed++
            $sKey = '{0}|{1}' -f $pa.gameKey, $pa.peer.deviceName
            if (-not $stats.ContainsKey($sKey)) { $stats[$sKey] = @{ pulled = 0; backedUp = 0; pushed = 0 } }
            $stats[$sKey].pushed++
            $summary.pushedFiles += [PSCustomObject]@{
                gameKey = $pa.gameKey; rel = $pa.rel; peer = $pa.peer.deviceName
                size = $pa.size; sha256 = $pa.sha256
            }
            Write-GssLog -StateDir $StateDir -Message ("PUSHED " + $desc + " sha=" + $pa.sha256.Substring(0, 12))
        } else {
            Add-GssError -Summary $summary -LogDir $StateDir -Msg ("push failed {0} -> {1}: HTTP {2} (peer agent may predate /put)" -f $pa.rel, $pa.peer.deviceName, $presp.code)
            $pr = $peerResult[$pa.peer.deviceId]
            if (-not $pr.reason) { $pr.reason = ('push failed {0}: HTTP {1}' -f $pa.rel, $presp.code) }
        }
    } catch {
        Add-GssError -Summary $summary -LogDir $StateDir -Msg ("push error {0} -> {1}: {2}" -f $pa.rel, $pa.peer.deviceName, $_.Exception.Message)
        $pr = $peerResult[$pa.peer.deviceId]
        if (-not $pr.reason) { $pr.reason = ('push error {0}: {1}' -f $pa.rel, $_.Exception.Message) }
    }
}
$summary.pushed = $totalPushed

# ==========================================================================================
# 9. prune backups: keep the newest $keep timestamps per (game, rel) slot
# ==========================================================================================
$bakRoot = Join-Path $StateDir 'backups'
if (-not $DryRun -and (Test-Path -LiteralPath $bakRoot)) {
    $slots = @{}
    Get-ChildItem -LiteralPath $bakRoot -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $tsDir = $_
        Get-ChildItem -LiteralPath $tsDir.FullName -Directory -ErrorAction SilentlyContinue | ForEach-Object {
            $gameDir = $_
            Get-ChildItem -LiteralPath $gameDir.FullName -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
                $relUnderGame = $_.FullName.Substring($gameDir.FullName.Length + 1)
                $slot = $gameDir.Name + '::' + $relUnderGame
                if (-not $slots.ContainsKey($slot)) { $slots[$slot] = @() }
                $slots[$slot] += [PSCustomObject]@{ ts = $tsDir.Name; file = $_.FullName }
            }
        }
    }
    foreach ($slot in $slots.Keys) {
        $list = @($slots[$slot] | Sort-Object ts -Descending)
        if ($list.Count -gt $keep) {
            foreach ($old in (@($list | Select-Object -Skip $keep))) {
                Remove-Item -LiteralPath $old.file -Force -ErrorAction SilentlyContinue
                Write-GssLog -StateDir $StateDir -Message ("PRUNE old backup {0}" -f $old.file)
            }
        }
    }
    # drop now-empty timestamp directories
    Get-ChildItem -LiteralPath $bakRoot -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        if (@(Get-ChildItem -LiteralPath $_.FullName -Recurse -File -ErrorAction SilentlyContinue).Count -eq 0) {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

# ==========================================================================================
# 10. done
# ==========================================================================================
$totalPulled = 0; $totalBackedUp = 0
foreach ($k in $stats.Keys) { $totalPulled += $stats[$k].pulled; $totalBackedUp += $stats[$k].backedUp }
$elapsedSec = (New-TimeSpan -Start $roundStart -End (Get-Date)).TotalSeconds
$elapsedStr = if ($elapsedSec -lt 60) { ('{0:0.0}s' -f $elapsedSec) } else { ('{0}m{1:00}s' -f [int]($elapsedSec / 60), [int]($elapsedSec % 60)) }
# 2026-12-23: per-peer OK/NOT-OK breakdown (user requirement: log must show which
# peers synced ok and which did not, with the reason).
$okCount = 0
foreach ($p in $peers) {
    $r = $peerResult[$p.deviceId]
    $id8 = $p.deviceId.Substring(0, [Math]::Min(8, $p.deviceId.Length))
    if ($r.ok -and -not $r.reason) {
        $okCount++
        Write-GssLog -StateDir $StateDir -Message ("PEER-RESULT {0} ({1}): OK pulled={2} pushed={3}" -f $r.name, $id8, $r.pulled, $r.pushed)
    } else {
        Write-GssLog -StateDir $StateDir -Message ("PEER-RESULT {0} ({1}): NOT-OK {2}" -f $r.name, $id8, $r.reason) -Level 'WARN'
    }
}
Write-GssLog -StateDir $StateDir -Message ("round finished: peers={0} peersOk={1} actions={2} pulled={3} backedUp={4} pushed={5} errors={6} dryRun={7} elapsed={8}" -f $peers.Count, $okCount, $actions.Count, $totalPulled, $totalBackedUp, $totalPushed, $summary.errors.Count, [bool]$DryRun, $elapsedStr)

}
finally {
    $summary | Add-Member -NotePropertyName elapsed -NotePropertyValue ([double]([math]::Round($elapsedSec, 1))) -Force
    $summaryPath = Join-Path $StateDir $(if ($DryRun) { 'dryrun-last-result.json' } else { 'last-result.json' })
    try {
        [System.IO.File]::WriteAllText($summaryPath, ($summary | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
    Exit-GssLock -StateDir $StateDir
}