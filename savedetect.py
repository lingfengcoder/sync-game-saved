#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""savedetect.py — 存档目录与元数据自动识别（纯标准库、best-effort、零第三方依赖）。

信号源（任一缺失不影响其余，全部只读）：
  1. 文件系统标记扫描：Unreal 引擎 <X>/Saved（优先兄弟 SaveGames）与通用
     存档目录名（saves/SaveData/Profile…）；系统/缓存目录剪枝 + 节点预算防跑飞。
  2. Ludusavi manifest.yaml：流式解析游戏条目，用路径特征段把候选挂到游戏名
     与 Steam ID（仅用于展示）。表源（2026-12-22 拍板）：EXE 随包快照 / 自动刷新缓存（git），不读本机 Ludusavi 的表
     data/manifest.yaml 快照（上游 MIT 许可，见 data/manifest-LICENSE.txt），
     因此查名能力不依赖 Ludusavi 是否安装。
  3. Ludusavi config.yaml：backup.path / roots 作为扫描根。
  4. %USERPROFILE%/Documents/Saved Games（常见系统存档点）。
  5. 清单表 files: 路径模式展开探测（表驱动发现，不依赖 Ludusavi 安装；
     <base>/<storeUserId> 等无法解析的占位符模式暂跳过）。

元数据推断：
  version         路径中的 vNN 词元（如「影之刃零 v38 解压即玩版」→ v38）；
  processName/exe 存档锚点内有界搜索 *.exe，优先词干匹配项目目录名；
  key             进程名小写净化（去 Project 前缀）。

本模块不触碰 Tk；GUI 应在线程里调用 detect()，再把结果交回主线程。
"""
import glob
import json
import os
import re
import sys

# ---------------------------------------------------------------- constants --
VERSION_RE = re.compile(
    r'(?:^|[\s_\-\.（(])(v\d{1,3}(?:\.\d{1,3}){0,2})(?:[\s_\-\.）)]|$)', re.I)
UNREAL_SAVED = 'saved'
UNREAL_SAVEGAMES = 'savegames'
GENERIC_SAVE_NAMES = {
    'saves', 'savedata', 'save data', 'savegames', 'saved games', 'gamesave',
    'game saves', 'profile', 'profiledata', 'profile data',
}
JUNK_DIRS = {
    '$recycle.bin', 'system volume information', 'windows', 'windowsapps',
    'node_modules', '.git', '.svn', '__pycache__', 'cache', 'caches',
    'temp', 'tmp', 'appdata', 'winsxs', 'assembly', 'installer',
    'package caches',
}
SAVE_EXT = {'.sav', '.dat', '.json', '.ini', '.xml', '.vdf', '.zip', '.7z',
            '.db', '.sqlite', '.profile', '.cfg'}
# manifest 路径特征段里的通用词（不作为游戏指纹）
GENERIC_TOKENS = {
    'saved', 'savegames', 'save', 'saves', 'savedata', 'steam', 'windows',
    'config', 'configs', 'setting', 'settings', 'userdata', 'remote',
    'remotedata', 'documents', 'games', 'game', 'data', 'files', 'store',
    'epic', 'gog', 'origin', 'uplay', 'cloud', 'backup', 'local',
    'localappdata', 'appdata',
}


# ------------------------------------------------------------ ludusavi ------
def default_ludusavi_dir():
    base = os.environ.get('APPDATA') or ''
    return os.path.join(base, 'ludusavi') if base else ''


def bundled_manifest_path():
    """随包内置的 manifest 快照（上游 MIT 许可，见 data/manifest-LICENSE.txt）。

    冻结运行取 PyInstaller 解包目录（sys._MEIPASS），源码运行取本模块旁的
    data/。返回空串表示快照不存在（调用方按"无清单"处理）。"""
    base = getattr(sys, '_MEIPASS', None) or os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(base, 'data', 'manifest.yaml')
    return p if os.path.isfile(p) else ''


def load_ludusavi(ludusavi_dir=None):
    """从 config.yaml 提取 backup.path 与 roots[].path（行级解析，免依赖）。"""
    d = ludusavi_dir or default_ludusavi_dir()
    backup_path, roots = '', []
    if not d:
        return backup_path, roots
    cfg = os.path.join(d, 'config.yaml')
    section = ''
    try:
        with open(cfg, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                s = line.rstrip('\n')
                if s and s[0] not in (' ', '\t', '-'):
                    section = s.rstrip(':').strip().lower()
                    continue
                m = re.search(r'path:\s*(.+)$', s)
                if not m:
                    continue
                val = m.group(1).strip()
                try:
                    val = json.loads(val)
                except Exception:
                    val = val.strip('"').strip("'")
                if not isinstance(val, str) or not val:
                    continue
                if section == 'backup':
                    backup_path = val
                elif section == 'roots':
                    roots.append(val)
    except OSError:
        pass
    return backup_path, roots


def scan_manifest(path, max_bytes=64 * 1024 * 1024):
    """流式解析 Ludusavi manifest：返回 [(游戏名, 特征段集合, steamId)]。

    只取双引号内含 '/' 的路径模式，切段后保留长度>=4 的纯字母数字段（去扩展名、
    去通用词），作为游戏指纹。steamId 优先 `steam: id:`，退而 `steamExtra` 首项。
    """
    games = []
    name, tokens, steam = None, set(), ''
    prev_steam = prev_extra = False
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            read = 0
            for line in f:
                read += len(line)
                if read > max_bytes:
                    break
                if line[:1] not in (' ', '\t', '-') and line.rstrip().endswith(':'):
                    if name:
                        games.append((name, tokens, steam))
                    name = line.rstrip()[:-1].strip() or None
                    tokens, steam = set(), ''
                    prev_steam = prev_extra = False
                    continue
                if name is None:
                    continue
                s = line.strip()
                if prev_steam:
                    m = re.match(r'id:\s*(\d+)\s*$', s)
                    if m:
                        steam = m.group(1)
                    prev_steam = False
                    if s:
                        continue
                if s == 'steam:':
                    prev_steam = True
                    continue
                if s == 'steamExtra:':
                    prev_extra = True
                    continue
                if prev_extra:
                    m = re.match(r'-\s*(\d+)\s*$', s)
                    if m:
                        if not steam:
                            steam = m.group(1)
                        prev_extra = False
                        continue
                    if s and not s.startswith('-'):
                        prev_extra = False
                for m in re.finditer(r'"([^"]+)"', line):
                    pat = m.group(1)
                    if '/' not in pat:
                        continue
                    for seg in pat.split('/'):
                        seg = seg.strip()
                        if not seg or seg.startswith(('*', '<')):
                            continue
                        seg = re.sub(r'\.[A-Za-z0-9]{1,5}$', '', seg)
                        if len(seg) >= 4 and re.fullmatch(r'[A-Za-z0-9_]+', seg):
                            t = seg.lower()
                            if t not in GENERIC_TOKENS:
                                tokens.add(t)
    except OSError:
        pass
    if name:
        games.append((name, tokens, steam))
    return games


# 结构段不是游戏特征：路径里的 saved/appdata/temp/steamapps 这类段在任何游戏身上
# 都长一样，拿去和 manifest 模式段求交只会产生假匹配（2026-12-22 实锤：Temp 下的
# 假树被 'temp' 段贴成 '2-in-1 Fluid Intelligence'，用户名段贴成 'Woodle Tree'）。
_NON_IDENTIFYING_SEGMENTS = {
    'saved', 'savegames', 'saves', 'save', 'appdata', 'local', 'localappdata',
    'temp', 'tmp', 'users', 'documents', 'desktop', 'downloads', 'programdata',
    'windowsapps', 'default', 'config', 'data', 'files', 'storage', 'profiles',
    'profile', 'settings', 'unity3d', 'steam', 'steamapps', 'common', 'games', 'game',
    # 实锤第二例：Barrimean 清单模式段里有 'test'，测试夹具目录 …\test\devA 被贴名
    'test', 'tests', 'bin', 'obj', 'build', 'dist', 'debug', 'release',
    'logs', 'log', 'cache', 'backup', 'backups',
}


# 2026-12-23 用户口径：设好存档目录 → 自动反推游戏目录（UE/unity 惯例后缀剥离）。
SAVE_DIR_SUFFIXES = {'savegames', 'saved', 'saves', 'save', 'savedata'}


def guess_game_dir(save_path):
    """存档目录 → 游戏目录启发式：剥 Saved/SaveGames 等惯例层与 Project* 层。

    例：…\\YZR\\PBZ\\ProjectPBZ\\Saved\\SaveGames → …\\YZR\\PBZ。
    返回 (dir|None, source)；剥不出或目标不存在返回 (None, None)。
    """
    p = os.path.normpath(save_path)
    base = p
    while True:
        name = os.path.basename(base).lower()
        if name in SAVE_DIR_SUFFIXES:
            base = os.path.dirname(base)
            continue
        if name.startswith('project') and len(name) > 7 and os.path.isdir(base):
            base = os.path.dirname(base)
            continue
        break
    if base != p and os.path.isdir(base):
        return base, '目录规则'
    return None, None


def _enrich(cands, games):
    # 用户名/上级目录段不是游戏特征：C:\Users\Administrator\... 的每条路径都含
    # 'administrator'，会与 manifest 里含同名单段的模式（如 unity3d 路径）假匹配，
    # 给任意存档目录贴错游戏名 → 跨机 key 对不上。2026-12-22 修复。
    skip = _NON_IDENTIFYING_SEGMENTS | {os.environ.get('USERNAME', '').lower()}
    for c in cands:
        segs = {p.lower() for p in c['savePath'].replace('/', os.sep).split(os.sep)
                if len(p) >= 4 and p.lower() not in skip}
        best = None
        for gname, gtokens, gsteam in games:
            if not gtokens:
                continue
            inter = gtokens & segs
            if inter:
                rank = (len(inter), len(max(inter, key=len)))
                if best is None or rank > best[0]:
                    best = (rank, gname, gsteam)
        if best:
            c['gameName'] = best[1]
            c['steamId'] = best[2]


# ------------------------------------------------------------ filesystem ----
def has_save_files(d, max_dirs=80, max_files=400):
    n = 0
    try:
        with os.scandir(d) as it:
            for e in it:
                n += 1
                if n > max_files:
                    return True
                try:
                    if e.is_file(follow_symlinks=False):
                        if os.path.splitext(e.name)[1].lower() in SAVE_EXT:
                            return True
                    elif e.is_dir(follow_symlinks=False):
                        with os.scandir(e.path) as it2:
                            for e2 in it2:
                                n += 1
                                if n > max_files:
                                    return True
                                try:
                                    if (e2.is_file(follow_symlinks=False)
                                            and os.path.splitext(e2.name)[1].lower() in SAVE_EXT):
                                        return True
                                except OSError:
                                    continue
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _scan_roots(roots, budget, max_depth):
    cands = {}
    state = {'nodes': 0, 'partial': False}

    def add(save_path, kind, score, root):
        rp = os.path.realpath(save_path)
        old = cands.get(rp)
        if old is not None:
            if score > old['score']:
                old.update(score=score, kind=kind, savePath=save_path)
            return
        rel = os.path.relpath(save_path, root)
        if rel in ('.', '..') or rel.startswith('..'):
            anchor = save_path
        else:
            anchor = os.path.join(root, rel.split(os.sep)[0])
        cands[rp] = {
            'savePath': save_path, 'kind': kind, 'score': score, 'anchor': anchor,
            'gameName': '', 'steamId': '', 'version': '',
            'processName': '', 'exePath': '', 'key': '',
        }

    def visit(d, depth, root):
        if state['nodes'] > budget:
            state['partial'] = True
            return
        state['nodes'] += 1
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        subs = []
        for e in entries:
            if state['nodes'] > budget:
                state['partial'] = True
                return
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
                low = e.name.lower()
            except OSError:
                continue
            if low in JUNK_DIRS:
                continue
            if low == UNREAL_SAVED:
                sg = None
                try:
                    for child in os.scandir(e.path):
                        try:
                            if (child.is_dir(follow_symlinks=False)
                                    and child.name.lower() == UNREAL_SAVEGAMES):
                                sg = child.path
                                break
                        except OSError:
                            continue
                except OSError:
                    pass
                if sg:
                    add(sg, 'unreal', 100, root)
                else:
                    add(e.path, 'unreal', 80, root)
                continue
            if low in GENERIC_SAVE_NAMES:
                if has_save_files(e.path):
                    add(e.path, 'generic', 60, root)
                continue
            subs.append(e.path)
        if depth < max_depth:
            for p in subs:
                visit(p, depth + 1, root)

    for r in roots:
        visit(r, 0, r)
    return list(cands.values()), state['partial']


# ------------------------------------------------------------- metadata -----
def guess_version(path):
    m = VERSION_RE.search(path)
    return m.group(1).lower() if m else ''


def find_exes(anchor, budget=20000, max_depth=6, limit=40):
    found = []
    state = {'n': 0}

    def visit(d, depth):
        if state['n'] > budget or len(found) >= limit:
            return
        state['n'] += 1
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            if state['n'] > budget or len(found) >= limit:
                return
            try:
                if e.is_file(follow_symlinks=False):
                    if e.name.lower().endswith('.exe'):
                        found.append(e.path)
                elif (e.is_dir(follow_symlinks=False) and depth < max_depth
                        and e.name.lower() not in JUNK_DIRS):
                    visit(e.path, depth + 1)
            except OSError:
                continue

    visit(anchor, 0)
    return found


def pick_exe(exes, project_dir_name):
    if not exes:
        return ''
    proj = (project_dir_name or '').lower()
    for p in exes:
        stem = os.path.splitext(os.path.basename(p))[0].lower()
        if len(stem) >= 3 and proj and (stem in proj or proj in stem):
            return p
    return exes[0]


def project_name(c):
    """存档路径向上剥掉标记层（SaveGames/Saved/saves…）后的项目目录名。"""
    p = c['savePath']
    while True:
        b = os.path.basename(p).lower()
        if b in (UNREAL_SAVEGAMES, UNREAL_SAVED) or b in GENERIC_SAVE_NAMES:
            parent = os.path.dirname(p)
            if parent and parent != p:
                p = parent
                continue
        break
    return os.path.basename(p)


def key_from(name):
    if not name:
        return ''
    k = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    if k.startswith('project-'):
        k = k[len('project-'):]
    elif k.startswith('project') and len(k) > 8:
        k = k[7:].lstrip('-')
    return k


# ------------------------------------------------------- table discovery ----
# 清单 files: 节里可在 Windows 上展开的占位符（Ludusavi 新格式语义）。
# <base>/<storeUserId>/<root>/<xdg*> 本机无法解析，含它们的模式暂跳过。
_TABLE_PLACEHOLDERS = (
    ('<home>', lambda: os.path.expanduser('~')),
    ('<winDocuments>', lambda: os.path.join(os.environ.get('USERPROFILE', ''), 'Documents')),
    ('<winAppData>', lambda: os.environ.get('APPDATA', '')),
    ('<winLocalAppData>', lambda: os.environ.get('LOCALAPPDATA', '')),
    ('<winProgramData>', lambda: os.environ.get('PROGRAMDATA', '')),
)
_FILE_PAT_RE = re.compile(r'^ {4}"([^"]+)"\s*:\s*$')


def _try_emit_table(pat, tags, name, out, added_dirs):
    """单条清单模式：save 标签且目录存在才产出候选，返回所选目录或 None。

    tags 非空且不含 save（如 config）→ 不是存档目录，跳过（2026-12-22 用户
    反馈：此前把 Config/settings/players 等 config 目录混进了候选）；无 tags
    的模式按旧约定视作 save。命中目录会登记进 added_dirs 防跨游戏重复。
    """
    if not pat or not name or '/' not in pat:
        return None
    if tags and 'save' not in tags:
        return None
    exp = os.path.expandvars(pat)
    for ph, fn in _TABLE_PLACEHOLDERS:
        if ph in exp:
            exp = exp.replace(ph, fn())
    if '<' in exp or not os.path.isabs(exp):
        return None
    if '*' in exp or '?' in exp:
        matches = glob.glob(exp)
    else:
        matches = [exp] if os.path.exists(exp) else []
    for mt in matches:
        d = mt if os.path.isdir(mt) else os.path.dirname(mt)
        d = os.path.normpath(d)
        if not d or d in added_dirs:
            continue
        added_dirs.add(d)
        out.append({
            'savePath': d, 'kind': 'manifest', 'score': 80, 'anchor': d,
            'gameName': name, 'steamId': '', 'version': '',
            'processName': '', 'exePath': '', 'key': '',
        })
        return d
    return None


def manifest_file_candidates(path, max_bytes=64 * 1024 * 1024):
    """流式解析清单 files: 节 → 按路径模式直接探测存档目录（表驱动发现）。

    只展开 tags 含 save（或无 tags）的模式；config 标签的目录不是存档目录。
    返回与 _scan_roots 同形状的候选列表（kind='manifest'、score=80），每款游戏
    只保留第一个命中的目录。纯只读、不触碰 Tk。
    """
    out, added_dirs = [], set()
    done_games = set()
    name = None
    in_files = False
    pend_pat = pend_name = None
    pend_tags = set()
    in_tags = False
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            read = 0
            for line in f:
                read += len(line)
                if read > max_bytes:
                    break
                top = line[:1] not in (' ', '\\t', '-') and line.rstrip().endswith(':')
                sec = (not top and line.startswith('  ') and not line.startswith('   ')
                       and line.strip().endswith(':'))
                m = _FILE_PAT_RE.match(line)
                if top or sec or m:
                    d = _try_emit_table(pend_pat, pend_tags, pend_name, out, added_dirs)
                    if d:
                        done_games.add(pend_name)
                    pend_pat = pend_name = None
                    pend_tags = set()
                    in_tags = False
                if top:
                    name = line.rstrip()[:-1].strip().strip('"') or None
                    in_files = False
                    continue
                if name is None or name in done_games:
                    continue
                if sec:
                    in_files = (line.strip() == 'files:')
                    continue
                if not in_files:
                    continue
                if m:
                    pend_pat, pend_name, pend_tags = m.group(1), name, set()
                    in_tags = False
                    continue
                if pend_pat is None:
                    continue
                if in_tags and line.startswith('        - '):
                    pend_tags.add(line.strip().lstrip('- ').strip().lower())
                elif line.startswith('      tags:'):
                    in_tags = True
                elif line.startswith('      '):
                    in_tags = False
            d = _try_emit_table(pend_pat, pend_tags, pend_name, out, added_dirs)
            if d:
                done_games.add(pend_name)
    except OSError:
        pass
    return out


# ------------------------------------------------------------ orchestrator --
def detect(roots=None, budget=150000, max_depth=8, use_ludusavi=True,
           manifest_path=None, ludusavi_dir=None, manifest_cache_path=None):
    """返回 (candidates, partial)。candidates 按 score 降序；每项为 dict：
    savePath/kind/score/gameName/steamId/version/processName/exePath/key/anchor。
    """
    rl = list(roots or [])
    if use_ludusavi:
        bp, lroots = load_ludusavi(ludusavi_dir)
        for r in [bp] + list(lroots):
            if r and os.path.isdir(r) and r not in rl:
                rl.append(r)
    doc = os.path.join(os.environ.get('USERPROFILE', ''), 'Documents', 'Saved Games')
    if doc and os.path.isdir(doc) and doc not in rl:
        rl.append(doc)
    rl = [r for r in rl if r and os.path.isdir(r)]

    mp = manifest_path
    if mp is None and use_ludusavi:
        # 2026-12-22 用户拍板：只用 git 表——自动刷新缓存 / EXE 随包快照
        # （同出 ludusavi-manifest GitHub 仓库）；本机 Ludusavi 的 manifest
        # 一律不读（装了也不用），行为跨机器一致。
        if manifest_cache_path and os.path.isfile(manifest_cache_path):
            mp = manifest_cache_path
        else:
            mp = bundled_manifest_path()

    cands, partial = _scan_roots(rl, budget, max_depth) if rl else ([], False)

    if mp and os.path.isfile(mp):
        try:
            _enrich(cands, scan_manifest(mp))
        except Exception:
            pass
        # 表驱动发现：清单 files: 的路径模式直接探测存档目录，不依赖
        # Ludusavi 安装与文件系统扫描根（2026-12-22 按用户要求加入）。
        try:
            added = {os.path.realpath(c['savePath']).lower() for c in cands}
            for tc in manifest_file_candidates(mp):
                rp = os.path.realpath(tc['savePath']).lower()
                if rp in added:
                    continue
                added.add(rp)
                cands.append(tc)
        except Exception:
            pass

    for c in cands:
        c['version'] = guess_version(c['savePath'])
        exe = pick_exe(find_exes(c['anchor']), project_name(c))
        c['exePath'] = exe
        c['processName'] = os.path.splitext(os.path.basename(exe))[0] if exe else ''
        # key 优先用清单游戏名（跨机一致）：exe 名（processName）随破解/重打包
        # 版本变化（同一游戏一台是 PBZ、另一台是 8za_v2），若用 exe 名派生 key，
        # 两台机器会自动识别出不同 key，同步对不上。2026-12-23。
        c['key'] = key_from(c.get('gameName') or c['processName'] or project_name(c))
    cands.sort(key=lambda c: (-c['score'], c['savePath'].lower()))
    return cands, partial