# test_push.py - /put endpoint + sync.ps1 push phase, end-to-end on local isolated dirs.
# Covers: new-file push, overwrite-with-receiver-backup, token gate, traversal gate,
# unknown-key gate, sha-mismatch-no-write, and a real sync round pushing A->B.
import hashlib, http.client, json, os, shutil, socket, subprocess, sys, tempfile, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILURES = []


def check(cond, msg):
    if not cond:
        FAILURES.append(msg)
        print('  FAIL:', msg)
    else:
        print('  ok  ', msg)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def post(port, path, body, token=None, sha=None, mtime=None):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    h = {}
    if token:
        h['X-Gss-Token'] = token
    if sha:
        h['X-Gss-Sha256'] = sha
    if mtime:
        h['X-Gss-Mtime'] = mtime
    c.request('POST', path, body, h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def wait_ping(port, tries=60):
    for _ in range(tries):
        try:
            c = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            c.request('GET', '/ping')
            r = c.getresponse()
            r.read()
            c.close()
            if r.status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.25)
    return False


def start_agent(statedir, cfgpath, port):
    return subprocess.Popen(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
         os.path.join(REPO, 'lib', 'Agent.ps1'),
         '-StateDir', statedir, '-ConfigPath', cfgpath,
         '-HttpPort', str(port), '-BindIp', '127.0.0.1'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def write_cfg(path, games, token, http_port):
    cfg = {'registry': {'url': '', 'token': token},
           'agent': {'httpPort': http_port, 'token': token, 'bindIp': ''},
           'games': games}
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(cfg, f)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def main():
    tmp = tempfile.mkdtemp(prefix='gsspush-')
    sA, sB = os.path.join(tmp, 'sA'), os.path.join(tmp, 'sB')
    dirA, dirB = os.path.join(tmp, 'savesA'), os.path.join(tmp, 'savesB')
    for d in (sA, sB, dirA, dirB):
        os.makedirs(d, exist_ok=True)
    os.makedirs(os.path.join(dirA, 'saves'), exist_ok=True)
    token = 'pushtest-token'
    pA_port, pB_port = free_port(), free_port()
    gameA = {'key': 'zzzpush', 'version': '1', 'savePath': dirA,
             'processName': '', 'enabled': True}
    gameB = dict(gameA, savePath=dirB)
    cfgA = os.path.join(tmp, 'cfgA.json')
    cfgB = os.path.join(tmp, 'cfgB.json')
    write_cfg(cfgA, [gameA], token, pA_port)
    write_cfg(cfgB, [gameB], token, pB_port)
    pA = pB = None
    try:
        pA = start_agent(sA, cfgA, pA_port)
        pB = start_agent(sB, cfgB, pB_port)
        check(wait_ping(pA_port), 'agent A ping')
        check(wait_ping(pB_port), 'agent B ping')

        # 1) new file push -> lands in receiver root, sha echoed
        body1 = b'SAVE-ONE-v1'
        st, resp = post(pB_port, '/put?key=zzzpush&path=saves/a.sav', body1,
                        token, sha(body1), '2026-12-23T00:00:00Z')
        check(st == 200 and resp.decode().strip() == sha(body1),
              'put new file 200 + sha echo (got %s)' % st)
        check(open(os.path.join(dirB, 'saves', 'a.sav'), 'rb').read() == body1,
              'new file landed in B root')

        # 2) overwrite -> receiver zips the WHOLE save root (date-named) before replacing
        body2 = b'SAVE-ONE-v2'
        st, _ = post(pB_port, '/put?key=zzzpush&path=saves/a.sav', body2, token, sha(body2))
        check(st == 200, 'put overwrite 200')
        check(open(os.path.join(dirB, 'saves', 'a.sav'), 'rb').read() == body2,
              'overwrite content = new bytes')
        import zipfile as _zf
        bakroot = os.path.join(sB, 'backups')
        zips = [f for f in (os.listdir(bakroot) if os.path.isdir(bakroot) else [])
                if f.endswith('.zip')]
        ok_zip = False
        for f in zips:
            with _zf.ZipFile(os.path.join(bakroot, f)) as z:
                names = [n.replace('\\', '/') for n in z.namelist()]
                if 'saves/a.sav' in names and z.read('saves/a.sav') == body1:
                    ok_zip = True
        check(len(zips) == 1 and ok_zip and
              all('_' in f and f.rsplit('_', 1)[-1].endswith('.zip') for f in zips),
              'pre-overwrite zip backup holds OLD bytes, date-named (%d zip(s))' % len(zips))

        # 3) gates: token, traversal, unknown key, sha mismatch
        st, _ = post(pB_port, '/put?key=zzzpush&path=saves/b.sav', b'X')
        check(st == 403, 'put without token 403')
        st, _ = post(pB_port, '/put?key=zzzpush&path=saves/b.sav', b'X', 'wrong-token')
        check(st == 403, 'put bad token 403')
        st, _ = post(pB_port, '/put?key=zzzpush&path=..%2F..%2Fevil.sav', b'X', token)
        check(st == 404, 'put traversal 404')
        check(not os.path.exists(os.path.join(tmp, 'evil.sav')),
              'no file written outside roots')
        st, resp = post(pB_port, '/put?key=nosuch&path=saves/b.sav', b'X', token)
        check(st == 404 and b'unknown game key' in resp, 'put unknown key 404')
        st, _ = post(pB_port, '/put?key=zzzpush&path=saves/b.sav', b'NEWBYTES',
                     token, '0' * 64)
        check(st == 400, 'put sha mismatch 400')
        check(open(os.path.join(dirB, 'saves', 'a.sav'), 'rb').read() == body2,
              'sha-mismatch left disk untouched')
        check(not os.path.exists(os.path.join(dirB, 'saves', 'b.sav')),
              'sha-mismatch wrote nothing')
        blog = os.path.join(sB, 'logs', 'sync-%s.log' % time.strftime('%Y%m%d'))
        btxt = open(blog, encoding='utf-8', errors='replace').read() if os.path.isfile(blog) else ''
        check('PUT received:' in btxt and '-> ' in btxt, 'receiver log shows PUT received + dest path')
        check('unknown game key' in btxt, 'receiver log shows unknown-key rejection')

        # 4) e2e: real sync round pushes local-only c.sav from A to B
        ov = os.path.join(tmp, 'ov.json')
        # m-4 hardening: the peer manifest must carry the deviceId the sender
        # believes owns it, so the override must use B's REAL device identity.
        with open(os.path.join(sB, 'device.json'), encoding='utf-8') as f:
            devB = json.load(f)
        with open(ov, 'w') as f:
            json.dump([{'deviceId': devB['deviceId'], 'deviceName': devB['deviceName'],
                        'host': '127.0.0.1', 'httpPort': pB_port}], f)
        body3 = b'SAVE-A-ONLY'
        with open(os.path.join(dirA, 'saves', 'c.sav'), 'wb') as f:
            f.write(body3)
        r = subprocess.run(
            ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
             os.path.join(REPO, 'sync.ps1'), '-Mode', 'manual',
             '-StateDir', sA, '-ConfigPath', cfgA, '-PeerOverrideFile', ov,
             '-RunId', 'testrun-1'],
            capture_output=True, timeout=180)
        check(r.returncode == 0, 'sync round exit 0 (rc=%s)' % r.returncode)
        check(os.path.isfile(os.path.join(dirB, 'saves', 'c.sav')) and
              open(os.path.join(dirB, 'saves', 'c.sav'), 'rb').read() == body3,
              'e2e pushed c.sav landed in B')
        logf = os.path.join(sA, 'logs', 'sync-%s.log' % time.strftime('%Y%m%d'))
        ltxt = open(logf, encoding='utf-8', errors='replace').read() if os.path.isfile(logf) else ''
        check('elapsed=' in ltxt, 'round finished carries elapsed=')
        logtxt = open(logf, encoding='utf-8', errors='replace').read() if os.path.isfile(logf) else ''
        check('PUSHED' in logtxt, 'e2e log has PUSHED line')
        check('pushed=1' in logtxt, 'round-finished reports pushed=1')
        prline = [l for l in logtxt.splitlines() if 'PEER-RESULT' in l]
        check(len(prline) == 1 and ': OK ' in prline[0] and 'pushed=1' in prline[0],
              'e2e log has one PEER-RESULT OK line with pushed=1 (got %r)' % (prline[:1],))
        with open(os.path.join(sA, 'last-result.json'), encoding='utf-8') as f:
            _res = json.load(f)
        check(_res.get('runId') == 'testrun-1', 'last-result carries the caller RunId')
        _pf = _res.get('pushedFiles') or []
        check(len(_pf) == 1 and _pf[0].get('rel') == 'saves/c.sav',
              'last-result lists pushed file detail (got %r)' % (_pf[:1],))
    finally:
        for p in (pA, pB):
            if p and p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILURES:
        print('FAIL: %d checks failed' % len(FAILURES))
        sys.exit(1)
    print('PASS: push (/put + sync push phase) all checks')


if __name__ == '__main__':
    main()