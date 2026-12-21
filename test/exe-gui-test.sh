#!/usr/bin/env bash
# exe-gui-test.sh - E2E for the packaged EXE against a loopback registry:
# engine extraction, agent auto-start, registration in /peers, agent /ping.
# Run: bash test/exe-gui-test.sh   (cds to repo root by itself)
set -u
ROOT="/d/download/GameSaveP2PSync"
cd "$ROOT"
ENG="$(cygpath -u "$LOCALAPPDATA")/GameSaveP2PSync"

# --- pre-clean: kill orphaned agents from previous runs (port 47951 must be free).
# NOTE: the agent path is engine\lib\Agent.ps1, so the CIM regex must be
# 'engine.*Agent' (a single '.' would only match one char and never match).
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | Where-Object { \$_.CommandLine -match 'engine.*Agent\.ps1' } | ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }" 2>/dev/null
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 47951 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id \$_.OwningProcess -Force -ErrorAction SilentlyContinue }" 2>/dev/null
sleep 1

# --- test game dir + config (forward slashes in savePath: zero backslash escaping) ---
mkdir -p test/exe-game
echo "test save data" > test/exe-game/save.dat
mkdir -p "$APPDATA/GameSaveP2PSync"
cat > "$APPDATA/GameSaveP2PSync/config.json" <<'CFG'
{
  "registry": {"url": "http://127.0.0.1:47860", "token": "exetest"},
  "agent": {"httpPort": 47951, "bindIp": "127.0.0.1"},
  "backup": {"keepPerFile": 10},
  "games": [
    {"key": "TestGame", "version": "v1", "processName": "", "savePath": "D:/download/GameSaveP2PSync/test/exe-game", "enabled": true}
  ],
  "ui": {"autoStartAgent": true}
}
CFG

# --- start loopback registry (the old script never did this) ---
mkdir -p test/exe-reg
rm -f test/exe-reg/registry.json
python registry.py --host 127.0.0.1 --port 47860 --token exetest \
  --state test/exe-reg/registry.json > test/exe-reg/reg.out 2>&1 &
REGPID=$!
sleep 2
echo "=== registry self-check:"
curl -s -m 3 -H "X-Gss-Token: exetest" "http://127.0.0.1:47860/peers?exclude="; echo

# --- launch EXE directly as a shell child (no cmd start quoting games) ---
"$ROOT/dist/GameSaveP2PSync.exe" > /tmp/exe-gui-test.out 2>&1 &
EXPID=$!

PASS=0; FAIL=0
chk() { if [ "$2" = "0" ]; then PASS=$((PASS+1)); echo "PASS: $1"; else FAIL=$((FAIL+1)); echo "FAIL: $1"; fi }

tasklist | grep -qi GameSaveP2PSync; chk "EXE process running" $?
[ -d "$ENG/engine/lib" ]; chk "engine extracted (lib present)" $?
[ -f "$ENG/engine/sync.ps1" ]; chk "engine sync.ps1 present" $?

# poll agent /ping (up to 60s), then poll /peers (up to 90s: an agent whose
# first registration raced a cold registry only re-registers at the next
# 60s heartbeat, so a fixed sleep can miss the window)
PINGOUT=""
for i in $(seq 1 60); do
  PINGOUT=$(curl -s -m 2 http://127.0.0.1:47951/ping 2>/dev/null)
  [ -n "$PINGOUT" ] && break
  sleep 1
done
[ -n "$PINGOUT" ]; chk "agent /ping responds: $PINGOUT" $?
REGOK=1
for i in $(seq 1 90); do
  curl -s -m 3 -H "X-Gss-Token: exetest" "http://127.0.0.1:47860/peers?exclude=" 2>/dev/null | grep -q 47951 && { REGOK=0; break; }
  sleep 1
done
[ "$REGOK" = "0" ]; chk "agent registered in /peers (polled)" $?

echo; echo "=== peers (full):"
curl -s -m 5 -H "X-Gss-Token: exetest" "http://127.0.0.1:47860/peers?exclude="; echo
echo "=== EXE stdout/stderr (first 5 lines):"
head -5 /tmp/exe-gui-test.out 2>/dev/null

# --- cleanup: kill EXE AND the agent (the agent can outlive the EXE and
# would squat port 47951 for the next run) ---
powershell -NoProfile -Command "Stop-Process -Name GameSaveP2PSync -Force -ErrorAction SilentlyContinue" 2>/dev/null
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | Where-Object { \$_.CommandLine -match 'engine.*Agent\.ps1' } | ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }" 2>/dev/null
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 47951 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id \$_.OwningProcess -Force -ErrorAction SilentlyContinue }" 2>/dev/null
sleep 1
kill $REGPID 2>/dev/null
echo "=== RESULT: pass=$PASS fail=$FAIL"
[ "$FAIL" -eq 0 ]