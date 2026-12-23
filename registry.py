#!/usr/bin/env python3
# ============================================================================
# registry.py - GameSaveP2PSync central registry (NAS-deployable, stdlib only).
#
# Devices register themselves here; the sync client reads the registered list
# to decide who to sync with. A shared token (X-Gss-Token header) gates every
# mutating/listing endpoint, so only authorised devices can register or list.
#
# Endpoints (all GET):
#   /ping                                  -> "pong"                (open)
#   /register?deviceId&deviceName&host&httpPort   (token) -> upsert self
#   /peers?exclude=<deviceId>              (token) -> {"ok":true,"peers":[...]}
#   /unregister?deviceId=<deviceId>        (token) -> remove entry
#
# State is persisted atomically to --state (registry.json) on every change and
# reloaded at startup, so the registry survives restarts.
#
# Run:  python3 registry.py --host 0.0.0.0 --port 47850 \
#           --token 'shared-passphrase' --state /path/to/registry.json
# ============================================================================
import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

LOCK = threading.Lock()
REG = {}            # deviceId -> {deviceId, deviceName, host, httpPort, lastSeenUtc}

# 心跳 60s 一次；超过 STALE_SECONDS 没续约的记录视为僵尸清掉（2026-12-23 加：
# 设备身份变化/旧 Agent 残留会留下永久僵尸记录，对端同步每轮报 deviceId mismatch）。
STALE_SECONDS = 300


def _prune_stale(reg):
    import datetime
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(seconds=STALE_SECONDS)
    for did in list(reg.keys()):
        s = reg[did].get('lastSeenUtc', '')
        try:
            dt = datetime.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ')
        except ValueError:
            continue  # 时间戳解析不了就保留，不误删
        if dt < cutoff:
            reg.pop(did, None)
REG_PATH = None
TOKEN = ''


def now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def save():
    tmp = REG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'devices': REG}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, REG_PATH)


def load():
    global REG
    if REG_PATH and os.path.exists(REG_PATH):
        try:
            with open(REG_PATH, encoding='utf-8') as f:
                data = json.load(f)
            REG = data.get('devices', {}) if isinstance(data, dict) else {}
        except Exception:
            REG = {}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json'):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep quiet; the agents log on their side

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path

        if path == '/ping':
            return self._send(200, 'pong', 'text/plain')

        # token gate
        tok = self.headers.get('X-Gss-Token', '')
        if TOKEN and tok != TOKEN:
            return self._send(403, json.dumps({'ok': False, 'error': 'bad or missing token'}))

        with LOCK:
            _prune_stale(REG)
            if path == '/register':
                did = q.get('deviceId', '')
                if not did:
                    return self._send(400, json.dumps({'ok': False, 'error': 'deviceId required'}))
                try:
                    port = int(q.get('httpPort', '0') or 0)
                except ValueError:
                    port = 0
                REG[did] = {
                    'deviceId': did,
                    'deviceName': q.get('deviceName', ''),
                    'host': q.get('host', ''),
                    'httpPort': port,
                    'lastSeenUtc': now_iso(),
                }
                save()
                return self._send(200, json.dumps({'ok': True, 'deviceId': did,
                                                   'lastSeenUtc': REG[did]['lastSeenUtc']}))

            if path == '/peers':
                exclude = q.get('exclude', '')
                peers = [d for k, d in REG.items() if k != exclude]
                return self._send(200, json.dumps({'ok': True, 'peers': peers},
                                                  ensure_ascii=False))

            if path == '/unregister':
                did = q.get('deviceId', '')
                REG.pop(did, None)
                save()
                return self._send(200, json.dumps({'ok': True}))

        self._send(404, json.dumps({'ok': False, 'error': 'not found'}))


def main():
    global REG_PATH, TOKEN
    ap = argparse.ArgumentParser(description='GameSaveP2PSync central registry')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=47850)
    ap.add_argument('--token', default='', help='shared token; empty = open (not recommended)')
    ap.add_argument('--state', required=True, help='path to registry.json (persisted)')
    args = ap.parse_args()

    REG_PATH = args.state
    TOKEN = args.token
    os.makedirs(os.path.dirname(os.path.abspath(REG_PATH)) or '.', exist_ok=True)
    load()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print('registry listening on %s:%d  state=%s  token=%s  loaded=%d device(s)'
          % (args.host, args.port, REG_PATH, 'set' if TOKEN else 'OPEN', len(REG)))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == '__main__':
    main()