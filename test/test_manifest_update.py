#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_manifest_update.py - manifest_updater 离线自测（本地 http.server 假上游）。

覆盖：版本探测解析 / needs_update 边界 / up-to-date 不下载 /
更新→下载→校验→原子替换→元数据 / 校验失败保留旧缓存 / 镜像链全断 /
离线路径仍记 last_check / 24h 节流与 force 旁路 / detect() 缓存层优先于随包快照。
所有网络端点都指向 127.0.0.1，不出外网。exit 0 = 全过。
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import manifest_updater as mu  # noqa: E402
import savedetect  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  ok   %s' % name)
    else:
        FAIL += 1
        print('  FAIL %s  %s' % (name, detail))


FAKE_YAML = (
    b"Test Game One:\n"
    b"  files:\n"
    b"    \"<base>/TestOne/Saved/*.sav\":\n"
    b"      tags:\n"
    b"        - save\n"
    b"Test Game Two:\n"
    b"  steam:\n"
    b"    id: 1146810\n"
    b"  files:\n"
    b"    \"<base>/TestTwo/Saved/*.dat\":\n"
    b"      tags:\n"
    b"        - save\n"
)
LATEST_SHA = 'cafe1234deadbeef'
LATEST_DATE = '2030-01-02T03:04:05Z'  # 未来时间：恒新于任何真实基线


class Handler(BaseHTTPRequestHandler):
    commits_body = b'[]'

    def do_GET(self):
        if self.path.startswith('/commits'):
            body, code = Handler.commits_body, 200
        elif self.path.startswith('/raw'):
            body, code = FAKE_YAML, 200
        else:
            body, code = b'', 404
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class ProxyHandler(BaseHTTPRequestHandler):
    """迷你 HTTP 代理：把绝对形式 GET 转发给源站（仅 http，离线测试够用）。"""

    def do_GET(self):
        try:
            import urllib.request as ur
            with ur.urlopen(self.path, timeout=5) as r:
                body, code = r.read(), r.status
            self.send_response(code)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            self.send_response(502)
            self.send_header('Content-Length', '0')
            self.end_headers()

    def log_message(self, *a):
        pass


def commits_body():
    return json.dumps([{'sha': LATEST_SHA,
                        'commit': {'committer': {'date': LATEST_DATE}}}]).encode()


def start_server():
    srv = HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, 'http://127.0.0.1:%d' % srv.server_address[1]


def main():
    srv, base = start_server()
    commits_url = base + '/commits'
    raw_url = base + '/raw'
    Handler.commits_body = commits_body()
    tmp = tempfile.mkdtemp(prefix='gss-manifest-test-')
    try:
        cache = os.path.join(tmp, 'manifest-cache.yaml')
        meta_p = os.path.join(tmp, 'manifest-cache.json')
        kw = dict(force=True, commits_url=commits_url, mirrors=[raw_url],
                  min_entries=1, min_bytes=1)

        print('[1] fetch_latest_commit 解析上游探测响应')
        latest = mu.fetch_latest_commit(5, url=commits_url)
        check('latest.sha', bool(latest) and latest['sha'] == LATEST_SHA, repr(latest))
        check('latest.date', bool(latest) and latest['date'] == LATEST_DATE)

        print('[2] needs_update 边界')
        check('无基线→需更新', mu.needs_update(latest, ''))
        check('基线=上游→不需', not mu.needs_update(latest, LATEST_DATE))
        check('基线更新→不需', not mu.needs_update(latest, '2031-01-01T00:00:00Z'))
        check('基线是垃圾→需更新', mu.needs_update(latest, 'not-a-date'))
        check('latest 缺失→不需', not mu.needs_update(None, ''))

        print('[3] up-to-date：基线已到上游，不下载不写缓存')
        with open(meta_p, 'w', encoding='utf-8') as f:
            json.dump({'upstream_date': LATEST_DATE}, f)
        r = mu.refresh(cache, meta_p, **kw)
        check('status=up-to-date', r['status'] == 'up-to-date', repr(r))
        check('未写缓存', not os.path.exists(cache))

        print('[4] 有更新：下载→校验→原子替换→元数据')
        os.unlink(meta_p)  # 无缓存元数据 → 基线回退随包 sidecar（旧于 LATEST）
        r = mu.refresh(cache, meta_p, **kw)
        check('status=updated', r['status'] == 'updated', repr(r))
        check('缓存内容与上游一致',
              os.path.isfile(cache) and open(cache, 'rb').read() == FAKE_YAML)
        m = mu.load_meta(meta_p)
        check('meta.upstream_sha', m.get('upstream_sha') == LATEST_SHA)
        check('meta.entries=2', m.get('entries') == 2, repr(m.get('entries')))
        check('meta.sha256 正确',
              m.get('sha256') == hashlib.sha256(FAKE_YAML).hexdigest())
        check('无 .tmp 残留',
              not [f for f in os.listdir(tmp) if f.endswith('.tmp')])

        print('[5] 校验失败：条目数不达标，旧缓存原样保留')
        old = open(cache, 'rb').read()
        os.unlink(meta_p)  # 清掉 [4] 写入的 upstream_date：否则基线已最新→直接 up-to-date，走不到下载/校验
        r = mu.refresh(cache, meta_p, force=True, commits_url=commits_url,
                       mirrors=[raw_url], min_entries=99999, min_bytes=1)
        check('status=verify-failed', r['status'] == 'verify-failed', repr(r))
        check('旧缓存未被覆盖', open(cache, 'rb').read() == old)

        print('[6] 下载失败：镜像链全断 → download-failed，旧缓存仍在')
        r = mu.refresh(cache, meta_p, force=True, commits_url=commits_url,
                       mirrors=[base + '/nope', base + '/nope2'],
                       min_entries=1, min_bytes=1)
        check('status=download-failed', r['status'] == 'download-failed', repr(r))
        check('旧缓存仍在', open(cache, 'rb').read() == old)

        print('[7] 离线：探测不可达 → offline，但仍记录 last_check')
        os.unlink(meta_p)
        r = mu.refresh(cache, meta_p, force=True, commits_url=base + '/dead',
                       mirrors=[raw_url], min_entries=1, min_bytes=1)
        check('status=offline', r['status'] == 'offline', repr(r))
        check('last_check 已记',
              bool(mu.load_meta(meta_p).get('last_check_utc')))

        print('[8] 节流：自动路径 24h 内跳过，force 旁路')
        m = mu.load_meta(meta_p)
        m['upstream_date'] = LATEST_DATE  # 模拟缓存已最新
        mu.save_meta(meta_p, m)
        r = mu.refresh(cache, meta_p, force=False, commits_url=commits_url,
                       mirrors=[raw_url], min_entries=1, min_bytes=1)
        check('自动→throttled', r['status'] == 'throttled', repr(r))
        r = mu.refresh(cache, meta_p, **kw)
        check('force→up-to-date', r['status'] == 'up-to-date', repr(r))

        print('[9] detect() 缓存层：无本机 Ludusavi 时缓存优先于随包快照')
        empty = tempfile.mkdtemp(prefix='gss-empty-lud-')
        root = tempfile.mkdtemp(prefix='gss-fake-root-')
        sv = os.path.join(root, 'TestOne', 'Saved')
        os.makedirs(sv)
        with open(os.path.join(sv, 'game.sav'), 'wb') as f:
            f.write(b'\x00' * 16)
        cands, _partial = savedetect.detect(roots=[root], budget=3000, max_depth=4,
                                            ludusavi_dir=empty,
                                            manifest_cache_path=cache)
        names = [c.get('gameName') for c in cands]
        check('缓存表 enrich 命中 Test Game One', 'Test Game One' in names,
              repr(names))
        shutil.rmtree(empty, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)

        print('[10] 代理：normalize_proxy + 经迷你代理探测/下载')
        check('空→None', mu.normalize_proxy('') is None)
        check('空白→None', mu.normalize_proxy('   ') is None)
        check('无协议→补 http://',
              mu.normalize_proxy('127.0.0.1:7890') == 'http://127.0.0.1:7890')
        check('带协议→原样',
              mu.normalize_proxy('http://p:1') == 'http://p:1')
        psrv = HTTPServer(('127.0.0.1', 0), ProxyHandler)
        threading.Thread(target=psrv.serve_forever, daemon=True).start()
        pbase = 'http://127.0.0.1:%d' % psrv.server_address[1]
        lat = mu.fetch_latest_commit(5, url=commits_url, proxy=pbase)
        check('经代理探测', bool(lat) and lat.get('sha') == LATEST_SHA, repr(lat))
        pdata, psrc = mu.download_manifest(10, mirrors=[raw_url], proxy=pbase)
        check('经代理下载', pdata == FAKE_YAML, repr(psrc))
        # 注意：Python 3.15 的 urllib 对**环回目标**有代理 bypass（ProxyHandler.proxy_open
        # 里 proxy_bypass(req.host) 命中即直连，与代理地址无关），所以"死代理→优雅失败"
        # 必须用非环回目标测；真实目标是 api.github.com（非环回），代理必然生效。
        lat2 = mu.fetch_latest_commit(3, url='http://192.0.2.1:9/commits',
                                      proxy='http://192.0.2.1:1')
        check('死代理+非环回目标→None', lat2 is None, repr(lat2))
        psrv.shutdown()
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    print('\n%d/%d PASS' % (PASS, PASS + FAIL))
    raise SystemExit(0 if FAIL == 0 else 1)


if __name__ == '__main__':
    main()