# ============================================================================
# run-registry-test.ps1 - local loopback end-to-end test for GameSaveP2PSync
# (registry model + shared-token gate).
#
# Starts a local Python registry + two device agents (devA, devB) on
# 127.0.0.1, runs one sync round from devA, then asserts:
#   * newer-mtime file wins and is pulled into devA
#   * the overwritten local file is backed up first
#   * a file only on the peer is pulled (new); a file only local is kept (no delete)
#   * a game with a version mismatch is NOT synced (version gate)
#   * SHA-256 of the synced file matches on both devices; remote mtime preserved
#   * registry gate: a wrong-token device fails to register (absent from /peers)
#   * peer token gate: a wrong-token agent rejects /manifest with HTTP 403
# Cleans up every process it starts.
# ============================================================================
$ErrorActionPreference = 'Stop'
$root  = 'D:\download\GameSaveP2PSync'
$test  = Join-Path $root 'test'
$devA  = Join-Path $test 'devA'
$devB  = Join-Path $test 'devB'
$devC  = Join-Path $test 'devC'
$regSt = Join-Path $test 'registry-state'
$Token = 'testtoken123'
$RegPort = 47860
$RegUrl  = "http://127.0.0.1:$RegPort"
$script:pass = 0; $script:fail = 0
$script:procs = @()

function Check { param($Name, $Cond)
    if ($Cond) { $script:pass++; Write-Host "PASS: $Name" -ForegroundColor Green }
    else       { $script:fail++; Write-Host "FAIL: $Name" -ForegroundColor Red }
}
function Stop-All {
    foreach ($p in $script:procs) {
        try { if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } } catch {}
    }
}

. (Join-Path $root 'lib\Common.ps1')
$py = (Get-Command python -ErrorAction Stop).Source

function Get-Peers {
    $ep = Split-GssEndpoint -Url $RegUrl
    try {
        $r = Invoke-GssHttpGet -PeerHost $ep.Host -Port $ep.Port -Target '/peers?exclude=' -Token $Token -TimeoutSec 5
        if ($r.code -eq 200) { return @((([System.Text.Encoding]::UTF8.GetString($r.body)) | ConvertFrom-Json).peers) }
    } catch {}
    return @()
}

try {
    # ---- fresh test dirs ----
    foreach ($d in @($devA, $devB, $devC, $regSt)) {
        if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force }
    }
    foreach ($d in @($devA, $devB, $regSt,
                     (Join-Path $devA 'state'), (Join-Path $devA 'saves\gameX'), (Join-Path $devA 'saves\gameY'),
                     (Join-Path $devB 'state'), (Join-Path $devB 'saves\gameX'), (Join-Path $devB 'saves\gameY'))) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }

    # ---- seed files ----
    $oldMT = (Get-Date '2026-01-01 10:00:00').ToUniversalTime()
    $newMT = (Get-Date '2026-06-01 10:00:00').ToUniversalTime()
    $aA = Join-Path $devA 'saves\gameX\a.txt'; $aB = Join-Path $devB 'saves\gameX\a.txt'
    [System.IO.File]::WriteAllText($aA, "AAA-old`n"); (Get-Item -LiteralPath $aA).LastWriteTimeUtc = $oldMT
    [System.IO.File]::WriteAllText($aB, "BBB-newer`n"); (Get-Item -LiteralPath $aB).LastWriteTimeUtc = $newMT
    [System.IO.File]::WriteAllText((Join-Path $devB 'saves\gameX\b.txt'), "only-in-B`n")
    [System.IO.File]::WriteAllText((Join-Path $devA 'saves\gameX\c.txt'), "only-in-A`n")
    [System.IO.File]::WriteAllText((Join-Path $devA 'saves\gameY\save.dat'), "A-v2`n")
    [System.IO.File]::WriteAllText((Join-Path $devB 'saves\gameY\save.dat'), "B-v1`n")

    # ---- configs ----
    $regCfg = [PSCustomObject]@{ url = $RegUrl; token = $Token }
    $cfgA = [PSCustomObject]@{
        registry = $regCfg
        agent    = [PSCustomObject]@{ httpPort = 47901; bindIp = '127.0.0.1' }
        backup   = [PSCustomObject]@{ keepPerFile = 10 }
        games    = @(
            [PSCustomObject]@{ key='gameX'; version='v1'; processName=''; savePath=(Join-Path $devA 'saves\gameX'); enabled=$true },
            [PSCustomObject]@{ key='gameY'; version='v2'; processName=''; savePath=(Join-Path $devA 'saves\gameY'); enabled=$true }
        )
    }
    $cfgB = [PSCustomObject]@{
        registry = $regCfg
        agent    = [PSCustomObject]@{ httpPort = 47902; bindIp = '127.0.0.1' }
        backup   = [PSCustomObject]@{ keepPerFile = 10 }
        games    = @(
            [PSCustomObject]@{ key='gameX'; version='v1'; processName=''; savePath=(Join-Path $devB 'saves\gameX'); enabled=$true },
            [PSCustomObject]@{ key='gameY'; version='v1'; processName=''; savePath=(Join-Path $devB 'saves\gameY'); enabled=$true }
        )
    }
    $cfgA | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $devA 'config.json') -Encoding UTF8
    $cfgB | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $devB 'config.json') -Encoding UTF8

    # ---- start registry ----
    $reg = Start-Process -FilePath $py -ArgumentList @(
        (Join-Path $root 'registry.py'), '--host', '127.0.0.1', '--port', "$RegPort",
        '--token', $Token, '--state', (Join-Path $regSt 'registry.json')) `
        -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $test 'registry.out.log') `
        -RedirectStandardError  (Join-Path $test 'registry.err.log')
    $script:procs += $reg
    Start-Sleep -Seconds 2

    # ---- start agents devA + devB ----
    $agA = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
        '-NoProfile','-ExecutionPolicy','Bypass','-File', (Join-Path $root 'lib\Agent.ps1'),
        '-StateDir', (Join-Path $devA 'state'), '-ConfigPath', (Join-Path $devA 'config.json'),
        '-HttpPort', '47901', '-BindIp', '127.0.0.1') -WindowStyle Hidden -PassThru
    $script:procs += $agA
    $agB = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
        '-NoProfile','-ExecutionPolicy','Bypass','-File', (Join-Path $root 'lib\Agent.ps1'),
        '-StateDir', (Join-Path $devB 'state'), '-ConfigPath', (Join-Path $devB 'config.json'),
        '-HttpPort', '47902', '-BindIp', '127.0.0.1') -WindowStyle Hidden -PassThru
    $script:procs += $agB

    # ---- wait until both registered ----
    $deadline = (Get-Date).AddSeconds(20); $peers = @()
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        $peers = Get-Peers
        if ($peers.Count -ge 2) { break }
    }
    Check 'registry lists 2 registered devices (devA+devB)' ($peers.Count -ge 2)

    # ---- run sync from devA ----
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'sync.ps1') `
        -Mode manual -StateDir (Join-Path $devA 'state') -ConfigPath (Join-Path $devA 'config.json')

    # ---- assertions ----
    Check 'devA gameX/a.txt == peer newer content (BBB-newer)' ((Get-Content -Raw -LiteralPath $aA) -eq "BBB-newer`n")
    $aMT = (Get-Item -LiteralPath $aA).LastWriteTimeUtc
    Check 'devA a.txt mtime preserved = remote 2026-06-01' ([Math]::Abs(($aMT - $newMT).TotalSeconds) -lt 2)
    $baks = @(Get-ChildItem -LiteralPath (Join-Path $devA 'state\backups') -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq 'a.txt' })
    Check 'overwritten local a.txt was backed up' ($baks.Count -ge 1)
    if ($baks.Count -ge 1) { Check 'backup content == AAA-old' ((Get-Content -Raw -LiteralPath $baks[0].FullName) -eq "AAA-old`n") }
    $bTxt = Join-Path $devA 'saves\gameX\b.txt'
    Check 'peer-only b.txt pulled into devA' ((Test-Path -LiteralPath $bTxt) -and ((Get-Content -Raw -LiteralPath $bTxt) -eq "only-in-B`n"))
    Check 'local-only c.txt kept (no deletion propagated)' ((Get-Content -Raw -LiteralPath (Join-Path $devA 'saves\gameX\c.txt')) -eq "only-in-A`n")
    Check 'gameY NOT synced (version gate v2 vs v1)' ((Get-Content -Raw -LiteralPath (Join-Path $devA 'saves\gameY\save.dat')) -eq "A-v2`n")
    $shaA = (Get-FileHash -LiteralPath $aA -Algorithm SHA256).Hash
    $shaB = (Get-FileHash -LiteralPath $aB -Algorithm SHA256).Hash
    Check 'SHA-256 devA==devB for a.txt after sync' ($shaA -eq $shaB)

    # ---- registry gate: wrong-token device cannot register ----
    New-Item -ItemType Directory -Force -Path $devC, (Join-Path $devC 'state') | Out-Null
    $cfgC = [PSCustomObject]@{
        registry = [PSCustomObject]@{ url = $RegUrl; token = 'WRONGTOKEN' }
        agent    = [PSCustomObject]@{ httpPort = 47903; bindIp = '127.0.0.1' }
        backup   = [PSCustomObject]@{ keepPerFile = 10 }
        games    = @()
    }
    $cfgC | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $devC 'config.json') -Encoding UTF8
    $agC = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
        '-NoProfile','-ExecutionPolicy','Bypass','-File', (Join-Path $root 'lib\Agent.ps1'),
        '-StateDir', (Join-Path $devC 'state'), '-ConfigPath', (Join-Path $devC 'config.json'),
        '-HttpPort', '47903', '-BindIp', '127.0.0.1') -WindowStyle Hidden -PassThru
    $script:procs += $agC
    Start-Sleep -Seconds 3
    $peers2 = Get-Peers
    $devCRegistered = @($peers2 | Where-Object { $_.httpPort -eq 47903 }).Count -gt 0
    Check 'registry gate: wrong-token device NOT registered' (-not $devCRegistered)

    # ---- peer token gate: devC agent (configured token 'WRONGTOKEN') gates
    #      /manifest on it, so a device without the right token gets nothing.
    #      Wait for devC's server, then probe it directly.
    $cDeadline = (Get-Date).AddSeconds(12)
    while ((Get-Date) -lt $cDeadline) {
        try { if ((Invoke-GssHttpGet -PeerHost '127.0.0.1' -Port 47903 -Target '/ping' -TimeoutSec 2).code -eq 200) { break } } catch {}
        Start-Sleep -Milliseconds 500
    }
    $rOk  = Invoke-GssHttpGet -PeerHost '127.0.0.1' -Port 47903 -Target '/manifest' -Token 'WRONGTOKEN'   -TimeoutSec 5
    Check 'peer token gate: agent serves /manifest to matching token (200)' ($rOk.code -eq 200)
    $rBad = Invoke-GssHttpGet -PeerHost '127.0.0.1' -Port 47903 -Target '/manifest' -Token 'testtoken123' -TimeoutSec 5
    Check 'peer token gate: agent rejects mismatched token with 403' ($rBad.code -eq 403)
    $rNo = Invoke-GssHttpGet -PeerHost '127.0.0.1' -Port 47903 -Target '/manifest' -TimeoutSec 5
    Check 'peer token gate: agent rejects missing token with 403' ($rNo.code -eq 403)

    Write-Host ''
    Write-Host ("==== RESULT: pass={0} fail={1} ====" -f $script:pass, $script:fail) -ForegroundColor $(if ($script:fail -eq 0) { 'Green' } else { 'Red' })
}
catch {
    Write-Host "TEST ERROR: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace
}
finally {
    Stop-All
    Write-Host 'cleanup done'
}