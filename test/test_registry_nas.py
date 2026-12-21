#!/usr/bin/env python3
# ============================================================================
# test_registry_nas.py - end-to-end tests for the NAS-side registry.py
#
# Spawns registry.py as a subprocess on a free loopback port with a test
# token, then exercises every endpoint, the token gate, concurrency, and
# state persistence across a restart. Pure stdlib; run anywhere Python 3.7+.
#
#   python test/test_registry_nas.py
#
# Exit code 0 = all checks pass; 1 = at least one failure.
# ============================================================================
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY = os.path.join(ROOT, 'registry.py')
TOKEN = 'nas-test-token-0123456789abcdef'
PASS = 0
FAIL = 0
CHILDREN = []


def check(name, cond, extra=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('PASS: %s' % name)
    else:
        FAIL += 1
        print('FAIL: %s %s' % (name, extra))


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(port, path, token=None, timeout=5):
    """Returns (status_code, body_bytes). Network errors -> (None, str)."""
    url = 'http://127.0.0.1:%d%s' % (port, path)
    r = urllib.request.Request(url)
    if token is not None:
        r.add_header('X-Gss-Token', token)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b''
        return e.code, body
    except Exception as e:
        return None, str(e).encode('utf-8', 'replace')


def spawn(port, state, token=TOKEN):
    log = open(state + '.out.log', 'w')
    p = subprocess.Popen(
        [sys.executable, REGISTRY, '--host', '127.0.0.1', '--port', str(port),
         '--token', token, '--state', state],
        stdout=log, stderr=subprocess.STDOUT)
    CHILDREN.append(p)
    for _ in range(60):
        try:
            socket.create_connection(('127.0.0.1', port), timeout=0.5).close()
            return p
        except OSError:
            time.sleep(0.1)
    raise RuntimeError('registry did not start; see %s' % log.name)


def kill(p):
    try:
        p.terminate()
        p.wait(timeout=5)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def register_qs(did, name='dev', host='10.0.0.1', port='47851'):
    return ('/register?deviceId=%s&deviceName=%s&host=%s&httpPort=%s'
            % (urllib.parse.quote(did), urllib.parse.quote(name), host, port))


def main():
    tmp = tempfile.mkdtemp(prefix='gss-reg-test-')
    state = os.path.join(tmp, 'registry.json')
    port = free_port()

    print('== registry.py endpoint tests (state=%s, port=%d)' % (state, port))
    spawn(port, state)

    # 1. /ping open, no token
    code, body = req(port, '/ping')
    check('/ping open -> 200 pong', code == 200 and body == b'pong', 'got %r %r' % (code, body))

    # 2. register with valid token
    code, body = req(port, register_qs('dev1', name='T5-Notebook'), TOKEN)
    ok = code == 200 and json.loads(body).get('ok') is True
    check('/register valid token -> 200 ok', ok, 'got %r %r' % (code, body))

    # 3. register without / wrong token -> 403
    code, _ = req(port, register_qs('devX'))
    check('/register no token -> 403', code == 403, 'got %r' % code)
    code, _ = req(port, register_qs('devX'), token='WRONG')
    check('/register wrong token -> 403', code == 403, 'got %r' % code)

    # 4. register missing deviceId -> 400
    code, _ = req(port, '/register?host=1', TOKEN)
    check('/register missing deviceId -> 400', code == 400, 'got %r' % code)

    # 5. malformed httpPort tolerated -> stored as 0
    code, _ = req(port, register_qs('dev-badport', port='abc'), TOKEN)
    check('/register malformed httpPort -> 200 (port=0)', code == 200, 'got %r' % code)

    # 6. peers listing + exclude
    code, body = req(port, '/peers?exclude=', TOKEN)
    peers = json.loads(body).get('peers', [])
    ids = {p['deviceId'] for p in peers}
    check('/peers lists registered devices', {'dev1', 'dev-badport'} <= ids, 'ids=%r' % ids)
    d1 = [p for p in peers if p['deviceId'] == 'dev1'][0]
    check('/peers entry has host/httpPort/deviceName',
          d1.get('host') == '10.0.0.1' and d1.get('httpPort') == 47851
          and d1.get('deviceName') == 'T5-Notebook' and 'lastSeenUtc' in d1)
    code, body = req(port, '/peers?exclude=dev1', TOKEN)
    ids2 = {p['deviceId'] for p in json.loads(body).get('peers', [])}
    check('/peers?exclude=dev1 drops dev1', 'dev1' not in ids2 and 'dev-badport' in ids2)

    # 7. non-ASCII deviceName round-trip
    code, _ = req(port, register_qs('dev-cn', name='影子-战刃零机'), TOKEN)
    code, body = req(port, '/peers?exclude=', TOKEN)
    names = {p['deviceId']: p.get('deviceName') for p in json.loads(body).get('peers', [])}
    check('non-ASCII deviceName round-trip', names.get('dev-cn') == '影子-战刃零机',
          'got %r' % names.get('dev-cn'))

    # 8. duplicate registration = upsert (single entry)
    code, _ = req(port, register_qs('dev1', name='T5-renamed', host='10.0.0.9'), TOKEN)
    code, body = req(port, '/peers?exclude=', TOKEN)
    peers = json.loads(body).get('peers', [])
    d1s = [p for p in peers if p['deviceId'] == 'dev1']
    check('re-register is upsert (1 entry, fields updated)',
          len(d1s) == 1 and d1s[0]['host'] == '10.0.0.9' and d1s[0]['deviceName'] == 'T5-renamed')

    # 9. concurrent registrations
    errors = []

    def worker(i):
        try:
            c, _b = req(port, register_qs('conc-%02d' % i, name='conc%d' % i), TOKEN)
            if c != 200:
                errors.append((i, c))
        except Exception as e:
            errors.append((i, str(e)))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    code, body = req(port, '/peers?exclude=', TOKEN)
    ids3 = {p['deviceId'] for p in json.loads(body).get('peers', [])}
    conc_ok = all(('conc-%02d' % i) in ids3 for i in range(12))
    check('12 concurrent registrations all land', conc_ok and not errors,
          'errors=%r' % errors[:3])

    # 10. unregister
    code, _ = req(port, '/unregister?deviceId=dev1', TOKEN)
    code, body = req(port, '/peers?exclude=', TOKEN)
    ids4 = {p['deviceId'] for p in json.loads(body).get('peers', [])}
    check('/unregister removes device', code == 200 and 'dev1' not in ids4)
    code, _ = req(port, '/unregister?deviceId=nobody', TOKEN)
    check('/unregister unknown deviceId -> 200 (idempotent)', code == 200, 'got %r' % code)

    # 11. unknown path -> 404
    code, _ = req(port, '/nope', TOKEN)
    check('unknown path -> 404', code == 404, 'got %r' % code)

    # 12. state file valid JSON with devices map
    with open(state, encoding='utf-8') as f:
        data = json.load(f)
    check('registry.json valid, has devices map',
          isinstance(data, dict) and isinstance(data.get('devices'), dict)
          and 'dev-cn' in data['devices'])

    # 13. persistence across restart
    expect = {p['deviceId']: p for p in
              json.loads(req(port, '/peers?exclude=', TOKEN)[1]).get('peers', [])}
    kill(CHILDREN[-1])
    CHILDREN.pop()
    time.sleep(0.3)
    spawn(port, state)
    code, body = req(port, '/peers?exclude=', TOKEN)
    got = {p['deviceId']: p for p in json.loads(body).get('peers', [])}
    check('restart restores all devices from registry.json', got == expect,
          'missing=%r' % (set(expect) - set(got)))

    # 14. empty token = open mode (documented; separate port+state)
    port2 = free_port()
    state2 = os.path.join(tmp, 'registry-open.json')
    spawn(port2, state2, token='')
    code, _ = req(port2, register_qs('open-dev'))
    code2, body = req(port2, '/peers?exclude=')
    open_ok = code == 200 and 'open-dev' in {p['deviceId'] for p in json.loads(body).get('peers', [])}
    check('--token "" -> open mode works (no header needed)', open_ok, 'got %r' % code)

    # cleanup
    for p in list(CHILDREN):
        kill(p)
    print('')
    print('==== RESULT: pass=%d fail=%d ====' % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())