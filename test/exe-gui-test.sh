#!/usr/bin/env bash
# exe-gui-test.sh - E2E: point the packaged EXE at a loopback registry,
# let it auto-start the agent, then verify registration end-to-end.
set -u
cd /d/download/GameSaveP2PSync

# test game dir
mkdir -p test/exe-game
echo "test save data" > test/exe-game/save.dat

# test config (loopback registry, autostart agent on port 47951)
mkdir -p "$APPDATA/GameSaveP2PSync"
cat > "$APPDATA/GameSaveP2PSync/config.json" <<'CFG'
{
  "registry": {"url": "http://127.0.0.1:47860", "token": "exetest"},
  "agent": {"httpPort": 47951, "bindIp": "127.0.0.1"},
  "backup": {"keepPerFile": 10},
  "games": [
    {"key": "TestGame", "version": "v1", "processName": "", "savePath": "D:\\download\\GameSaveP2PSync\\test\\exe-game", "enabled": true}
  ],
  "ui": {"autoStartAgent": true}
}
CFG

sleep 2
# launch the packaged EXE (detached)
cmd //c start "" "D:\\download\\GameSaveP2PSync\\dist\\GameSaveP2PSync.exe"
sleep 14

echo === process ===
tasklist //FI "IMAGENAME eq GameSaveP2PSync.exe" | tail -2
echo === engine-extracted ===
ls -R "$LOCALAPPDATA/GameSaveP2PSync/engine" 2>&1
echo === agent-port ===
curl -s -m 3 "http://127.0.0.1:47951/ping" || echo "(no agent ping)"
echo
echo === peers-from-registry ===
curl -s -m 5 -H "X-Gss-Token: exetest" "http://127.0.0.1:47860/peers?exclude="
echo