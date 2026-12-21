# ============================================================================
# attack-test.ps1 - C-1 / m-4 hardening verification.
#
# A fake malicious peer (local python http server) serves a manifest whose
# file rel is a path traversal ('../../evil-pwned.txt', future mtime so it
# would win the merge if accepted). Two scenarios:
#   S1: peer entry deviceId MATCHES the fake manifest -> manifest accepted,
#       but the traversal rel must be dropped at candidate level (WARN
#       "IGNORED unsafe rel") and NOTHING may be written outside the save root.
#   S2: peer entry deviceId DIFFERS from the manifest's -> whole manifest
#       must be rejected ("manifest deviceId mismatch" in errors).
# Cleanup kills the fake server and any devAtk agent sync.ps1 ensured.
# ============================================================================
$ErrorActionPreference = 'Stop'
$root   = 'D:\download\GameSaveP2PSync'
$test   = Join-Path $root 'test'
$devAtk = Join-Path $test 'devAtk'
$fakePy = Join-Path $test 'fake-evil-peer.py'
$script:pass = 0; $script:fail = 0
function Check { param($Name, $Cond)
    if ($Cond) { $script:pass++; Write-Host "PASS: $Name" -ForegroundColor Green }
    else       { $script:fail++; Write-Host "FAIL: $Name" -ForegroundColor Red }
}
function Get-AllLogs { param($StateDir)
    $d = Join-Path $StateDir 'logs'
    if (-not (Test-Path -LiteralPath $d)) { return '' }
    ((Get-ChildItem -LiteralPath $d -File -ErrorAction SilentlyContinue |
        ForEach-Object { Get-Content -Raw -LiteralPath $_.FullName -ErrorAction SilentlyContinue }) -join "`n")
}

@'
import http.server, json, hashlib
PAYLOAD = b'PWNED-BY-EVIL-PEER'
FILES = [{'rel': '../../evil-pwned.txt', 'size': len(PAYLOAD),
          'mtimeUtc': '2030-01-01T00:00:00Z',
          'sha256': hashlib.sha256(PAYLOAD).hexdigest()}]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/manifest'):
            body = json.dumps({'protocol': 1, 'deviceId': 'attacker-fake-id',
                               'deviceName': 'evil',
                               'games': [{'key': 'gameX', 'version': 'v1', 'files': FILES}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif self.path.startswith('/file'):
            self.send_response(200)
            self.send_header('Content-Length', str(len(PAYLOAD)))
            self.end_headers(); self.wfile.write(PAYLOAD)
        else:
            self.send_response(404); self.send_header('Content-Length', '0'); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(('127.0.0.1', 47999), H).serve_forever()
'@ | Set-Content -LiteralPath $fakePy -Encoding UTF8

$fake = $null
try {
    # fresh devAtk; make sure no evil file lingers anywhere in the tree
    if (Test-Path -LiteralPath $devAtk) { Remove-Item -LiteralPath $devAtk -Recurse -Force }
    New-Item -ItemType Directory -Force -Path (Join-Path $devAtk 'state'), (Join-Path $devAtk 'saves\gameX') | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $devAtk 'saves\gameX\mine.dat'), "mine`n")
    Get-ChildItem -LiteralPath $test -Recurse -Filter 'evil-pwned.txt' -ErrorAction SilentlyContinue | Remove-Item -Force
    if (Test-Path -LiteralPath (Join-Path $root 'evil-pwned.txt')) { Remove-Item -LiteralPath (Join-Path $root 'evil-pwned.txt') -Force }

    $cfg = [PSCustomObject]@{
        registry = [PSCustomObject]@{ url = 'http://127.0.0.1:1'; token = 'atk' }
        agent    = [PSCustomObject]@{ httpPort = 47998; bindIp = '127.0.0.1' }
        backup   = [PSCustomObject]@{ keepPerFile = 10 }
        games    = @([PSCustomObject]@{ key = 'gameX'; version = 'v1'; processName = ''; savePath = (Join-Path $devAtk 'saves\gameX'); enabled = $true })
    }
    $cfg | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $devAtk 'config.json') -Encoding UTF8

    $py = (Get-Command python).Source
    $fake = Start-Process -FilePath $py -ArgumentList @($fakePy) -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 2

    $syncArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File', (Join-Path $root 'sync.ps1'),
        '-Mode','manual','-StateDir', (Join-Path $devAtk 'state'),
        '-ConfigPath', (Join-Path $devAtk 'config.json'))

    # ---- S1: matching deviceId, hostile rel ----
    $ovFile = Join-Path $devAtk 'override.json'
    '[{"deviceId":"attacker-fake-id","deviceName":"evil","host":"127.0.0.1","httpPort":47999}]' |
        Set-Content -LiteralPath $ovFile -Encoding UTF8
    & powershell.exe @syncArgs '-PeerOverrideFile' $ovFile | Out-Null
    $evil = @(Get-ChildItem -LiteralPath $test -Recurse -Filter 'evil-pwned.txt' -ErrorAction SilentlyContinue) +
             @(Get-Item -LiteralPath (Join-Path $root 'evil-pwned.txt') -ErrorAction SilentlyContinue)
    Check 'S1: traversal target NOT written anywhere' ($evil.Count -eq 0)
    Check 'S1: hostile rel logged IGNORED unsafe' ((Get-AllLogs (Join-Path $devAtk 'state')) -match 'IGNORED unsafe rel')
    Check 'S1: local mine.dat untouched' ((Get-Content -Raw -LiteralPath (Join-Path $devAtk 'saves\gameX\mine.dat')) -eq "mine`n")

    # ---- S2: mismatched deviceId -> whole manifest rejected ----
    $lr2 = Join-Path $devAtk 'state\last-result.json'
    if (Test-Path -LiteralPath $lr2) { Remove-Item -LiteralPath $lr2 -Force }
    '[{"deviceId":"some-other-id","deviceName":"evil","host":"127.0.0.1","httpPort":47999}]' |
        Set-Content -LiteralPath $ovFile -Encoding UTF8
    & powershell.exe @syncArgs '-PeerOverrideFile' $ovFile | Out-Null
    $lr = Get-Content -Raw -LiteralPath $lr2 | ConvertFrom-Json
    Check 'S2: deviceId mismatch recorded as error' (@($lr.errors | Where-Object { "$_" -match 'deviceId mismatch' }).Count -gt 0)
    Check 'S2: still nothing written outside save root' (
        @(Get-ChildItem -LiteralPath $test -Recurse -Filter 'evil-pwned.txt' -ErrorAction SilentlyContinue).Count -eq 0)

    Write-Host ''
    Write-Host ("==== RESULT: pass={0} fail={1} ====" -f $script:pass, $script:fail) -ForegroundColor $(if ($script:fail -eq 0) { 'Green' } else { 'Red' })
}
catch {
    Write-Host "TEST ERROR: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace
}
finally {
    if ($fake -and -not $fake.HasExited) { Stop-Process -Id $fake.Id -Force -ErrorAction SilentlyContinue }
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'devAtk' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host 'cleanup done'
}