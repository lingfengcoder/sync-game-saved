#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manifest_updater.py - Ludusavi 清单表快照的自动更新（纯标准库）。

背景：savedetect 查名依赖 Ludusavi 的 manifest.yaml（社区游戏清单，MIT，
上游 mtkennerly/ludusavi-manifest 的 data/manifest.yaml，GitHub Actions 每日
自动导入 PCGamingWiki 变更）。随包快照是静态拷贝，本模块提供
「轻量查版本 → 有更新才下载 → 校验通过才原子替换缓存」：

  * 查版本：GitHub API commits?path=data/manifest.yaml&per_page=1（约 1KB）。
  * 下载：  API raw 媒体类型（Accept: application/vnd.github.raw），jsDelivr
            镜像兜底。raw.githubusercontent.com 在部分网络 TLS 不通，不列。
  * 校验：  下载件用 savedetect.scan_manifest 真实解析，条目数达标才放行，
            防损坏/截断/代理劫持页（另有最小字节数门槛）。
  * 替换：  先写临时文件再 os.replace 原子替换；元数据（拉取时间/上游提交/
            sha256/字节数/条目数）随存旁路。任何失败一律保留旧缓存，
            离线时行为与没有本模块完全一致。

缓存位置由调用方传入（GUI 用 %APPDATA%\\GameSaveP2PSync\\manifest-cache.yaml）。
所有函数都是同步阻塞的——GUI 调用方必须放 worker 线程，勿上主线程。
"""
import hashlib
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone

import savedetect

REPO = 'mtkennerly/ludusavi-manifest'
MANIFEST_PATH = 'data/manifest.yaml'
COMMITS_URL = ('https://api.github.com/repos/%s/commits?path=%s&per_page=1'
               % (REPO, MANIFEST_PATH.replace('/', '%2F')))
API_RAW_URL = 'https://api.github.com/repos/%s/contents/%s' % (REPO, MANIFEST_PATH)
JSDELIVR_URL = 'https://cdn.jsdelivr.net/gh/%s@master/%s' % (REPO, MANIFEST_PATH)
USER_AGENT = 'GameSaveP2PSync/manifest-updater'
DEFAULT_THROTTLE_S = 24 * 3600


# ------------------------------------------------------------------ http ----
def normalize_proxy(p):
    """代理地址归一化：空 → None（直连）；无协议前缀补 http://；原样返回合法串。"""
    s = str(p or '').strip()
    if not s:
        return None
    if '://' not in s:
        s = 'http://' + s
    return s


def _http_get(url, timeout, headers=None, max_bytes=64 * 1024 * 1024, proxy=None):
    h = {'User-Agent': USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
        resp = opener.open(req, timeout=timeout)
    else:
        resp = urllib.request.urlopen(req, timeout=timeout)
    with resp as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('response exceeds %d bytes' % max_bytes)
    return data


def fetch_latest_commit(timeout=10, url=None, proxy=None):
    """轻量版本探测：上游最近一次触及 data/manifest.yaml 的提交。

    返回 {'sha', 'date'}（date 形如 2026-12-21T23:59:19Z）；离线/异常返回 None。"""
    try:
        data = _http_get(url or COMMITS_URL, timeout,
                         headers={'Accept': 'application/vnd.github+json'},
                         proxy=proxy)
        arr = json.loads(data.decode('utf-8', 'replace'))
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            e = arr[0]
            date = (((e.get('commit') or {}).get('committer')) or {}).get('date') or ''
            return {'sha': str(e.get('sha') or ''), 'date': str(date)}
    except Exception:
        pass
    return None


def download_manifest(timeout=120, mirrors=None, proxy=None):
    """按镜像顺序下载清单。返回 (bytes, source_url)；全部失败返回 (None, None)。"""
    urls = list(mirrors) if mirrors else [API_RAW_URL, JSDELIVR_URL]
    for u in urls:
        hdr = {'Accept': 'application/vnd.github.raw'} if 'api.github.com' in u else None
        try:
            return _http_get(u, timeout, headers=hdr, proxy=proxy), u
        except Exception:
            continue
    return None, None


# ----------------------------------------------------------------- meta ----
def _now_utc():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_iso(s):
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except Exception:
        return None


def load_meta(meta_path):
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def save_meta(meta_path, meta):
    """原子写元数据（临时文件 + replace），不留半截 JSON。"""
    d = os.path.dirname(meta_path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d or '.', prefix='.manifest-meta-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        os.replace(tmp, meta_path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def bundled_sidecar_path():
    """随包快照的出处元数据（data/manifest.meta.json）。冻结取 _MEIPASS。"""
    base = getattr(sys, '_MEIPASS', None) or os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(base, 'data', 'manifest.meta.json')
    return p if os.path.isfile(p) else ''


def read_bundled_meta():
    p = bundled_sidecar_path()
    if not p:
        return {}
    try:
        with open(p, 'r', encoding='utf-8') as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def default_cache_paths(app_dir):
    """(cache_yaml, meta_json) 路径；app_dir 通常是 %APPDATA%\\GameSaveP2PSync。"""
    return (os.path.join(app_dir, 'manifest-cache.yaml'),
            os.path.join(app_dir, 'manifest-cache.json'))


# ------------------------------------------------------------- update ------
def needs_update(latest, base_date):
    """latest={'sha','date'}；base_date=当前生效表对应的上游提交时间（ISO）。

    无基线（首次运行且随包 sidecar 也缺失）→ 视为需要更新；latest 拿不到 → False。"""
    if not latest or not latest.get('date'):
        return False
    l = _parse_iso(latest['date'])
    if l is None:
        return False
    b = _parse_iso(base_date) if base_date else None
    if b is None:
        return True
    return l > b


def _verify_bytes(data, min_entries):
    """用 savedetect.scan_manifest 真实解析下载件；条目数达标才放行。

    返回条目数；解析失败或不足 min_entries 返回 None。"""
    fd, tmp = tempfile.mkstemp(prefix='gss-manifest-verify-', suffix='.yaml')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        games = savedetect.scan_manifest(tmp)
        return len(games) if len(games) >= min_entries else None
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def _atomic_write_cache(cache_path, data):
    d = os.path.dirname(cache_path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d or '.', prefix='.manifest-cache-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp, cache_path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def refresh(cache_path, meta_path, throttle_s=DEFAULT_THROTTLE_S,
            check_timeout=10, dl_timeout=120, min_entries=1000,
            min_bytes=1024 * 1024, force=False, commits_url=None, mirrors=None,
            proxy=None):
    """查版本 →（有更新才）下载 → 校验 → 原子替换缓存。同步阻塞，调用方放 worker。

    返回 dict，status ∈ updated | up-to-date | throttled | offline |
    download-failed | verify-failed | error，附 latest/bytes/sha256/entries/
    source/error 细节。除 last_check_utc 外，任何失败路径都不动旧缓存与旧元数据。"""
    out = {'status': 'error', 'error': None}
    meta = {}
    try:
        meta = load_meta(meta_path)
        now = _now_utc()
        last = _parse_iso(meta.get('last_check_utc') or '')
        if not force and last and (now - last).total_seconds() < throttle_s:
            out.update(status='throttled', last_check=meta.get('last_check_utc'))
            return out

        latest = fetch_latest_commit(check_timeout, url=commits_url, proxy=proxy)
        if latest is None:
            out['status'] = 'offline'
        else:
            base = (meta.get('upstream_date')
                    or read_bundled_meta().get('upstream_commit_date_utc') or '')
            if not needs_update(latest, base):
                out.update(status='up-to-date', latest=latest)
            else:
                data, src = download_manifest(dl_timeout, mirrors=mirrors, proxy=proxy)
                if data is None:
                    out.update(status='download-failed', latest=latest)
                elif len(data) < min_bytes:
                    out.update(status='verify-failed', latest=latest,
                               error='体积过小（%d B），疑似错误页或截断' % len(data))
                else:
                    n = _verify_bytes(data, min_entries)
                    if n is None:
                        out.update(status='verify-failed', latest=latest,
                                   error='清单解析失败或条目数不足 %d' % min_entries)
                    else:
                        _atomic_write_cache(cache_path, data)
                        meta.update({
                            'schema': 1, 'kind': 'cache',
                            'fetched_at_utc': _iso(now),
                            'upstream_sha': latest.get('sha') or '',
                            'upstream_date': latest.get('date') or '',
                            'source': src or '',
                            'bytes': len(data),
                            'sha256': hashlib.sha256(data).hexdigest(),
                            'entries': n,
                        })
                        out.update(status='updated', latest=latest, bytes=len(data),
                                   sha256=meta['sha256'], entries=n, source=src)
        # 无论成败都记录本次检查时间（节流与展示用）
        meta['last_check_utc'] = _iso(now)
        save_meta(meta_path, meta)
        return out
    except Exception as e:
        out.update(status='error', error=repr(e))
        return out