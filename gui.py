#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gui.py - GameSaveP2PSync 设备端控制面板（tkinter，单文件 GUI）。

功能
  * 注册中心：地址 + 共享令牌配置、测试连接（/ping + 带令牌 /peers 验证）
  * 游戏管理：添加/编辑/移除多个存档目录；展示本地游戏版本（版本门：版本不一致互不同步）
  * 本机 Agent：启动/停止（Agent.ps1 只读服务），随 GUI 自动启动
  * 设备状态：读注册中心 /peers 名单，逐台探测 /ping 判断在线/离线，10 秒自动刷新
  * 同步：调 sync.ps1 跑一轮（立即同步 / 预演 DryRun），展示逐文件结果与错误
  * 配置持久化 %APPDATA%\\GameSaveP2PSync\\config.json；设备身份 state\\device.json

打包（单 EXE，引擎脚本内嵌）：
  pyinstaller --noconfirm --onefile --windowed --name GameSaveP2PSync gui.py ^
    --add-data "sync.ps1;engine" ^
    --add-data "lib\\Common.ps1;engine\\lib" ^
    --add-data "lib\\Agent.ps1;engine\\lib" ^
    --add-data "registry.py;engine" ^
    --add-data "setup-firewall.ps1;engine"
"""
import hashlib
import json
import os
import manifest_updater
import savedetect
import shutil
import socket
import subprocess
import sys
import time
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

IS_FROZEN = getattr(sys, 'frozen', False)
APP_NAME = 'GameSaveP2PSync'
DEFAULT_HTTP_PORT = 47851
CREATE_NO_WINDOW = 0x08000000

# 深色（黑）主题调色板
D_BG      = '#121212'   # 主背景
D_BG2     = '#1e1e1e'   # 表格/文本区背景
D_BG3     = '#2a2a2a'   # 输入框/按钮背景
D_FG      = '#e8e8e8'   # 主文字
D_FG_DIM  = '#9aa0a6'   # 次级文字
D_BORDER  = '#3c3c3c'
D_SEL     = '#2d4a6e'   # 选中背景
# 内嵌引擎文件（相对 engine 根的路径；打包与解包保持同一结构，
# 因为 sync.ps1 依赖 <root>\lib\Common.ps1、Agent.ps1 同目录点源 Common.ps1）
ENGINE_BUNDLE = [
    'sync.ps1',
    os.path.join('lib', 'Common.ps1'),
    os.path.join('lib', 'Agent.ps1'),
    'registry.py',
    'setup-firewall.ps1',
]


# ---------------------------------------------------------------- paths ------
def appdata_dir():
    # 数据根（config/state/backups/engine）：用户要求（2026-12-23）独立子目录 GameSaveP2PSyncData，放 EXE 同目录下。
    # 优先级：环境变量 GSS_DATA_DIR -> EXE 同目录下的 GameSaveP2PSyncData 子目录 -> 不可写时 %APPDATA% 兜底。
    env = os.environ.get('GSS_DATA_DIR')
    if env:
        d = env
        os.makedirs(d, exist_ok=True)
        return d
    if getattr(sys, 'frozen', False):
        d = os.path.dirname(os.path.abspath(sys.executable))
    else:
        d = os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(d, 'GameSaveP2PSyncData')
    try:
        os.makedirs(d, exist_ok=True)
        return d
    except OSError:
        pass  # EXE 目录不可写（如 Program Files）时兜底 %APPDATA%
    base = os.environ.get('APPDATA') or os.path.join(os.path.expanduser('~'), '.config')
    d = os.path.join(base, APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


APP_DIR = appdata_dir()
CONFIG_PATH = os.path.join(APP_DIR, 'config.json')
STATE_DIR = os.path.join(APP_DIR, 'state')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def resolve_engine_root():
    """返回 (root, agent_ps1, sync_ps1)。冻结运行时把内嵌引擎解包到
    %LOCALAPPDATA%\\GameSaveP2PSync\\engine（内容变化才覆盖）。"""
    if not IS_FROZEN:
        root = os.path.dirname(os.path.abspath(__file__))
    else:
        root = os.path.join(APP_DIR, 'engine')
        os.makedirs(root, exist_ok=True)
        src_root = getattr(sys, '_MEIPASS', '')
        for rel in ENGINE_BUNDLE:
            src = os.path.join(src_root, 'engine', rel)
            dst = os.path.join(root, rel)
            if not os.path.isfile(src):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.isfile(dst) or sha256_file(src) != sha256_file(dst):
                shutil.copy2(src, dst)
    return (root,
            os.path.join(root, 'lib', 'Agent.ps1'),
            os.path.join(root, 'sync.ps1'))


# --------------------------------------------------------------- config ------
DEFAULT_CFG = {
    'registry': {'url': '', 'token': ''},
    'agent': {'httpPort': DEFAULT_HTTP_PORT, 'bindIp': ''},
    'backup': {'keepPerFile': 10},
    'games': [],
    'scanRoots': [],
    'ui': {'autoStartAgent': True},
}


def _merge_defaults(cfg):
    out = json.loads(json.dumps(DEFAULT_CFG))
    for k, v in (cfg or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def load_config():
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding='utf-8') as f:
                return _merge_defaults(json.load(f))
        except Exception:
            pass
    return _merge_defaults({})


def save_config(cfg):
    tmp = CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


# ------------------------------------------------------ device identity ------
# 与 Common.ps1 的 Get-GssDevice 完全同构（deviceId/deviceName/createdAt），
# Agent.ps1 / sync.ps1 会复用这里生成的 device.json。
def get_device():
    os.makedirs(STATE_DIR, exist_ok=True)
    dev_file = os.path.join(STATE_DIR, 'device.json')
    if os.path.isfile(dev_file):
        try:
            with open(dev_file, encoding='utf-8') as f:
                d = json.load(f)
            if d.get('deviceId'):
                return d
        except Exception:
            pass
    d = {
        'deviceId': uuid.uuid4().hex[:16],
        'deviceName': os.environ.get('COMPUTERNAME') or socket.gethostname(),
        'createdAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
    }
    tmp = dev_file + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, dev_file)
    return d


# ----------------------------------------------------------------- http ------
def http_get(url, token='', timeout=6):
    """返回 (status_code_or_None, body_bytes)。网络错误 status=None。"""
    req = urllib.request.Request(url)
    if token:
        req.add_header('X-Gss-Token', token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b''
        return e.code, body
    except Exception as e:
        return None, str(e).encode('utf-8', 'replace')


def port_open(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def list_ipv4_addrs():
    """本机全部可用 IPv4（排除环回/链路本地），返回 [(ip, 网卡别名)]。
    2026-12-23 方案C：把可选同步地址全列出来给用户挑，避免自动绑定挑中
    虚拟网卡（EasyTier）地址后对端无路由。"""
    try:
        out = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { "
             "$_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
             "ForEach-Object { $_.IPAddress + '|' + $_.InterfaceAlias }"],
            capture_output=True, timeout=20)
        txt = (out.stdout or b'').decode('mbcs', 'replace')
    except Exception:
        return []
    rows = []
    for line in txt.splitlines():
        if '|' not in line:
            continue
        ip, alias = line.split('|', 1)
        ip, alias = ip.strip(), alias.strip()
        if ip and ip not in [r[0] for r in rows]:
            rows.append((ip, alias))
    return rows


def agent_probe_addrs(bind_ip):
    """All plausible addresses a local Agent might listen on: explicit bindIp,
    loopback, and EVERY non-link-local IPv4 the hostname resolves to.

    Enumeration order disagrees across tools: on the 2026-12-22 incident box,
    PowerShell Get-NetIPAddress (Resolve-GssBindIp) bound the agent to
    10.126.126.2 while Python getaddrinfo returned 10.180.17.108 FIRST. The old
    probe took only the first address, false-negatived the live agent, and
    start_agent spawned a duplicate that died on the port conflict."""
    addrs = []
    if bind_ip:
        addrs.append(bind_ip)
    addrs.append('127.0.0.1')
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith('127.') or ip.startswith('169.254.'):
                continue
            if ip not in addrs:
                addrs.append(ip)
    except Exception:
        pass
    return addrs


def probe_agent(bind_ip, port, timeout=1):
    """Probe every candidate address IN PARALLEL; return (any_hit, [hits]).

    Parallel matters: black-hole NIC addresses each burn the full timeout, and
    serial probing stacked ~1s per address (the old main-thread stall)."""
    addrs = agent_probe_addrs(bind_ip)
    hits = []

    def one(a):
        if port_open(a, port, timeout=timeout):
            hits.append(a)

    ts = [threading.Thread(target=one, args=(a,), daemon=True) for a in addrs]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=timeout + 1.5)
    return bool(hits), hits


def agent_log_tail(state_dir, max_lines=40):
    """Last lines of the newest engine log (Write-GssLog puts agent AND sync
    lines in <state_dir>/logs/sync-YYYYMMDD.log). Best-effort, [] on error."""
    try:
        import glob
        files = sorted(glob.glob(os.path.join(state_dir, 'logs', 'sync-*.log')))
        if not files:
            return []
        with open(files[-1], 'r', encoding='utf-8', errors='replace') as f:
            return f.readlines()[-max_lines:]
    except Exception:
        return []


def norm_registry_url(u):
    u = (u or '').strip().rstrip('/')
    if u and not u.startswith(('http://', 'https://')):
        u = 'http://' + u
    return u


def count_files(root):
    n = 0
    for _dir, _dirs, files in os.walk(root):
        n += len(files)
    return n


def parse_iso_utc(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00'))
    except Exception:
        return None


def ago_text(s):
    dt = parse_iso_utc(s)
    if not dt:
        return '-'
    sec = (datetime.now(timezone.utc) - dt).total_seconds()
    if sec < 0:
        return '刚刚'
    if sec < 90:
        return '%d 秒前' % int(sec)
    if sec < 5400:
        return '%d 分钟前' % int(sec // 60)
    if sec < 86400:
        return '%d 小时前' % int(sec // 3600)
    return '%d 天前' % int(sec // 86400)


# ------------------------------------------------------------------- app -----
class App:
    def __init__(self, root):
        self.root = root
        root.title('GameSaveP2PSync · 局域网存档同步')
        root.geometry('1000x850')
        root.minsize(860, 620)

        self.cfg = load_config()
        self.dev = get_device()
        self.engine_root, self.agent_ps1, self.sync_ps1 = resolve_engine_root()
        self.agent_proc = None
        self.sync_running = False
        self._build_ui()

        self.refresh_games()
        self.refresh_self_row()
        self.tick_agent_status()
        self.tick_peers()
        self.refresh_manifest_label()
        # 启动即自动查清单表更新（24h 节流；worker 线程联网，失败静默沿用旧表）
        self.root.after(2500, lambda: self._check_manifest(False))

        # 随 GUI 自动启动 agent（注册中心已配置时）
        if self.cfg['ui'].get('autoStartAgent') and norm_registry_url(self.cfg['registry']['url']):
            self.root.after(600, self.start_agent)

        root.protocol('WM_DELETE_WINDOW', self.on_close)

    # ------------------------------------------------------------ UI -------
    def _build_ui(self):
        pad = {'padx': 8, 'pady': 4}

        # ---- 注册中心 ----
        f1 = ttk.LabelFrame(self.root, text=' 注册中心（NAS） ')
        f1.pack(fill='x', **pad)
        r0 = ttk.Frame(f1); r0.pack(fill='x', padx=6, pady=3)
        ttk.Label(r0, text='地址：').pack(side='left')
        self.url_var = tk.StringVar(value=norm_registry_url(self.cfg['registry']['url']))
        ttk.Entry(r0, textvariable=self.url_var, width=42).pack(side='left', padx=(0, 10))
        ttk.Label(r0, text='秘钥：').pack(side='left')
        self.token_var = tk.StringVar(value=self.cfg['registry']['token'])
        self.token_entry = ttk.Entry(r0, textvariable=self.token_var, width=24, show='*')
        self.token_entry.pack(side='left', padx=(0, 6))
        self.show_token = tk.BooleanVar(value=False)
        ttk.Checkbutton(r0, text='显示', variable=self.show_token,
                        command=self._toggle_token).pack(side='left', padx=(0, 10))
        ttk.Button(r0, text='测试连接', command=self.test_connection).pack(side='left', padx=4)
        ttk.Button(r0, text='保存配置', command=self.save_cfg).pack(side='left', padx=4)
        self.reg_status_var = tk.StringVar(value='注册中心：未测试')
        ttk.Label(f1, textvariable=self.reg_status_var, foreground=D_FG_DIM).pack(
            anchor='w', padx=8, pady=(0, 4))

        # ---- 本机 / Agent ----
        f2 = ttk.LabelFrame(self.root, text=' 本机 ')
        f2.pack(fill='x', **pad)
        r1 = ttk.Frame(f2); r1.pack(fill='x', padx=6, pady=3)
        ttk.Label(r1, text='设备：%s（%s）' % (self.dev['deviceName'], self.dev['deviceId'][:8])).pack(side='left')
        self.agent_status_var = tk.StringVar(value='Agent：检测中…')
        ttk.Label(r1, textvariable=self.agent_status_var, foreground=D_FG_DIM).pack(side='left', padx=14)
        ttk.Label(r1, text='端口：').pack(side='left', padx=(14, 0))
        self.port_var = tk.StringVar(value=str(self.cfg['agent'].get('httpPort') or DEFAULT_HTTP_PORT))
        ttk.Entry(r1, textvariable=self.port_var, width=7).pack(side='left', padx=4)
        ttk.Label(r1, text='同步地址：').pack(side='left', padx=(10, 0))
        self.bind_var = tk.StringVar(value=self.cfg['agent'].get('bindIp') or '')
        self.bind_combo = ttk.Combobox(r1, textvariable=self.bind_var, width=20,
                                       state='readonly')
        self.bind_combo.pack(side='left', padx=4)
        self.bind_note_var = tk.StringVar(value='')
        ttk.Label(r1, textvariable=self.bind_note_var,
                  foreground=D_FG_DIM).pack(side='left', padx=2)
        ttk.Button(r1, text='刷新', width=5,
                   command=self._refresh_bind_list).pack(side='left', padx=2)
        self._bind_rows = []
        self._refresh_bind_list()
        self.bind_combo.bind('<<ComboboxSelected>>',
                             lambda e: self._refresh_bind_note())
        # 按钮单独一行：r1 内容超过窗口宽度时尾部控件会被裁掉看不见（2026-12-23 用户反馈"停止 Agent"不可见）
        r2 = ttk.Frame(f2); r2.pack(fill='x', padx=6, pady=(0, 4))
        ttk.Button(r2, text='启动 Agent', command=self.start_agent).pack(side='left', padx=4)
        ttk.Button(r2, text='停止 Agent', command=self.stop_agent_full).pack(side='left', padx=4)
        self.autostart_var = tk.BooleanVar(value=bool(self.cfg['ui'].get('autoStartAgent', True)))
        ttk.Button(r2, text='日志窗口', command=self._open_log_window).pack(side='left', padx=4)
        ttk.Checkbutton(r2, text='随 GUI 启动', variable=self.autostart_var).pack(side='left', padx=8)

        # ---- 同步游戏 ----
        f3 = ttk.LabelFrame(self.root, text=' 同步的游戏（本地版本见"版本"列；版本门：两端版本一致才互相同步） ')
        f3.pack(fill='both', expand=False, **pad)
        cols = ('key', 'version', 'path', 'files', 'enabled')
        self.game_tree = ttk.Treeview(f3, columns=cols, show='headings', height=5)
        for c, text, w in (('key', '游戏标识', 130), ('version', '版本', 80),
                           ('path', '存档目录', 420), ('files', '文件数', 70),
                           ('enabled', '启用', 50)):
            self.game_tree.heading(c, text=text)
            self.game_tree.column(c, width=w, anchor='w')
        sb = ttk.Scrollbar(f3, orient='vertical', command=self.game_tree.yview)
        self.game_tree.configure(yscrollcommand=sb.set)
        self.game_tree.pack(side='left', fill='both', expand=True, padx=(6, 0), pady=4)
        sb.pack(side='left', fill='y', pady=4)
        r2 = ttk.Frame(f3); r2.pack(side='left', fill='y', padx=6, pady=4)
        ttk.Button(r2, text='添加游戏', command=self.add_game).pack(fill='x', pady=2)
        ttk.Button(r2, text='编辑', command=self.edit_game).pack(fill='x', pady=2)
        ttk.Button(r2, text='移除', command=self.remove_game).pack(fill='x', pady=2)
        ttk.Button(r2, text='启用/停用', command=self.toggle_game).pack(fill='x', pady=2)
        ttk.Separator(r2).pack(fill='x', pady=6)
        self.sync_btn = ttk.Button(r2, text='立即同步', command=lambda: self.run_sync(False))
        self.sync_btn.pack(fill='x', pady=2)
        self.dry_btn = ttk.Button(r2, text='预演(DryRun)', command=lambda: self.run_sync(True))
        self.dry_btn.pack(fill='x', pady=2)
        ttk.Button(r2, text='查看日志', command=self.show_log).pack(fill='x', pady=2)
        ttk.Separator(r2).pack(fill='x', pady=6)
        self.manifest_var = tk.StringVar(value='清单表：—')
        ttk.Label(r2, textvariable=self.manifest_var, foreground=D_FG_DIM,
                  wraplength=104, justify='left').pack(fill='x', pady=(0, 2))
        self.manifest_btn = ttk.Button(r2, text='检查表更新',
                                       command=lambda: self._check_manifest(True))
        self.manifest_btn.pack(fill='x', pady=2)
        ttk.Separator(r2).pack(fill='x', pady=6)
        ttk.Label(r2, text='下载代理(可选)', foreground=D_FG_DIM).pack(fill='x')
        self.proxy_var = tk.StringVar(
            value=str((self.cfg.get('ui') or {}).get('manifestProxy', '') or ''))
        ttk.Entry(r2, textvariable=self.proxy_var, width=14).pack(fill='x', pady=(0, 2))
        ttk.Label(r2, text='例 http://127.0.0.1:7890\n留空=直连',
                  foreground=D_FG_DIM, wraplength=104,
                  justify='left').pack(fill='x')

        # ---- 设备状态 ----
        f4 = ttk.LabelFrame(self.root, text=' 设备状态（来自注册中心；在线=直接探测对方 /ping 成功） ')
        f4.pack(fill='both', expand=True, **pad)
        pcols = ('name', 'addr', 'status', 'seen')
        self.peer_tree = ttk.Treeview(f4, columns=pcols, show='headings', height=6)
        for c, text, w in (('name', '设备', 180), ('addr', '地址', 200),
                           ('status', '状态', 90), ('seen', '最后心跳', 120)):
            self.peer_tree.heading(c, text=text)
            self.peer_tree.column(c, width=w, anchor='w')
        self.peer_tree.tag_configure('online', foreground='#4ade80')
        self.peer_tree.tag_configure('offline', foreground='#f87171')
        self.peer_tree.tag_configure('self', foreground='#60a5fa')
        psb = ttk.Scrollbar(f4, orient='vertical', command=self.peer_tree.yview)
        self.peer_tree.configure(yscrollcommand=psb.set)
        self.peer_tree.pack(side='left', fill='both', expand=True, padx=(6, 0), pady=4)
        psb.pack(side='left', fill='y', pady=4)
        r3 = ttk.Frame(f4); r3.pack(side='left', fill='y', padx=6, pady=4)
        ttk.Button(r3, text='刷新', command=self.tick_peers_now).pack(fill='x', pady=2)

        # ---- 结果 / 日志 ----
        f5 = ttk.LabelFrame(self.root, text=' 同步结果 / 日志 ')
        # side=bottom + before=f4：结果面板固定贴底、且在设备状态(f4)之前分配空间。
        # 否则 pack 按调用序分配，窗口高度不够时最后打包的 f5/状态栏会被裁掉（日志写进不可见面板的 bug）。
        f5.pack(side='bottom', fill='x', before=f4, **pad)
        # 拖拽条：上下拖改日志面板行数，双击复位 8 行（2026-12-23 用户要"能放大缩小"）。
        self._sash_y = None
        sash = tk.Frame(self.root, height=5, bg=D_BG3, cursor='size', takefocus=0)
        sash.pack(side='bottom', fill='x', before=f5)
        sash.bind('<Button-1>', lambda e: setattr(self, '_sash_y', None))
        sash.bind('<B1-Motion>', self._sash_drag)
        sash.bind('<Double-Button-1>', lambda e: self.result_box.configure(height=8))
        self.result_box = tk.Text(f5, height=8, state='disabled', font=('Consolas', 9),
                                  bg=D_BG2, fg=D_FG, insertbackground=D_FG,
                                  relief='flat', padx=6, pady=4)
        rsb = ttk.Scrollbar(f5, command=self.result_box.yview)
        self.result_box.configure(yscrollcommand=rsb.set)
        rsb.pack(side='right', fill='y', padx=(0, 6), pady=4)
        self.result_box.pack(fill='both', expand=True, padx=(6, 0), pady=4)

        self.status_var = tk.StringVar(value='就绪')
        ttk.Label(self.root, textvariable=self.status_var, anchor='w',
                  foreground=D_FG_DIM).pack(side='bottom', fill='x', before=f5, padx=10, pady=(0, 6))

    def _toggle_token(self):
        self.token_entry.configure(show='' if self.show_token.get() else '*')

    def log(self, text):
        """双写：状态栏（单行速览）+ 日志面板历史（追加、可滚动、上限 2000 行）+ 日志窗口（若开着）。
        旧版只写状态栏 → 面板从无历史、用户"看不到日志"（2026-12-23 修）。"""
        self.status_var.set(text)
        if not hasattr(self, '_log_buf'):
            self._log_buf = []
            self._log_win = None
        line = '%s %s' % (datetime.now().strftime('%H:%M:%S'), text)
        self._log_buf.append(line)
        if len(self._log_buf) > 2000:
            del self._log_buf[:-2000]
        box = self.result_box
        # 2026-12-23 用户口径：日志倒序（最新在最上）。贴顶跟随，翻查旧行时不抢滚动。
        at_top = box.yview()[0] <= 0.01
        box.configure(state='normal')
        box.insert('0.0', line + '\n')
        if at_top:
            box.see('1.0')
        else:
            box.yview('scroll', 1, 'units')
        box.configure(state='disabled')
        self._log_window_push(line, at_top)

    def result(self, text):
        self.log(text)

    def _sash_drag(self, ev):
        if self._sash_y is None:
            self._sash_y = ev.y_root
            self._sash_h0 = int(self.result_box.cget('height'))
            return
        h = max(4, min(80, self._sash_h0 + (self._sash_y - ev.y_root) // 18))
        self.result_box.configure(height=h)

    def _log_window_push(self, line, at_top):
        w = getattr(self, '_log_win', None)
        if w is None or not w.winfo_exists():
            return
        txt = self._log_win_txt
        txt.configure(state='normal')
        txt.insert('0.0', line + '\n')
        if at_top:
            txt.see('1.0')
        else:
            txt.yview('scroll', 1, 'units')
        txt.configure(state='disabled')

    def _tail_log_loop(self):
        # 2026-12-23: mirror agent-event / WARN / ERROR lines from the state log file
        # into the panel (self.log keeps newest-first). Makes the RECEIVING machine's
        # GUI show what it received (PUT received / BACKUP / rejects) without opening
        # the file. Polls every 2s; follows date rollover; never raises into Tk.
        import glob
        import time as _t
        off = 0
        cur = None
        while not getattr(self, '_tail_stop', False):
            try:
                logs = sorted(glob.glob(os.path.join(STATE_DIR, 'logs', 'sync-*.log')))
                latest = logs[-1] if logs else None
                if latest and latest != cur:
                    cur = latest
                    off = 0
                if latest:
                    size = os.path.getsize(latest)
                    if size > off:
                        with open(latest, 'rb') as f:
                            f.seek(off)
                            chunk = f.read()
                        off += len(chunk)
                        for raw in chunk.decode('utf-8', errors='replace').split('\n'):
                            raw = raw.rstrip('\r')
                            if raw and _gss_tail_match(raw):
                                # Tkinter 非线程安全：镜像线程不能直接碰控件，
                                # 经 after 调回主线程（2026-12-23 面板卡死根因修复）。
                                self.root.after(0, self.log, raw)
            except Exception:
                pass
            _t.sleep(2)

    def _open_log_window(self):
        w = getattr(self, '_log_win', None)
        if w is not None and w.winfo_exists():
            w.lift()
            return
        w = self._log_win = tk.Toplevel(self.root)
        w.title('同步日志（可缩放 / 可滚动）')
        sw = w.winfo_screenwidth()
        sh = w.winfo_screenheight()
        w.geometry('%dx%d' % (min(1480, int(sw * 0.85)), min(920, int(sh * 0.85))))
        w.resizable(True, True)
        w.configure(bg=D_BG)
        bar = ttk.Frame(w)
        bar.pack(side='bottom', fill='x')
        ttk.Button(bar, text='复制全部', command=self._log_copy).pack(side='left', padx=6, pady=4)
        ttk.Button(bar, text='最大化', command=lambda ww=w: ww.state('zoomed')).pack(side='left', padx=4)
        ttk.Label(bar, text='上限 2000 行；最新在最上；新日志贴顶，翻查时不抢滚动').pack(side='left', padx=8)
        ttk.Button(bar, text='关闭', command=w.destroy).pack(side='right', padx=6, pady=4)
        txt = self._log_win_txt = tk.Text(w, wrap='char', state='disabled',
                                          bg=D_BG2, fg=D_FG, insertbackground=D_FG,
                                          relief='flat', padx=6, pady=4)
        sb = ttk.Scrollbar(w, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        txt.pack(fill='both', expand=True, padx=(6, 0), pady=4)
        txt.configure(state='normal')
        txt.insert('1.0', '\n'.join(reversed(self._log_buf)))
        txt.configure(state='disabled')
        txt.see('end')

    def _log_copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append('\n'.join(self._log_buf))
        self.log('日志已全部复制到剪贴板（%d 行）' % len(self._log_buf))

    # ----------------------------------------------------------- config -----
    def save_cfg(self):
        url = norm_registry_url(self.url_var.get())
        try:
            port = int(self.port_var.get())
            assert 1 <= port <= 65535
        except Exception:
            messagebox.showerror('端口无效', 'Agent 端口必须是 1-65535 的整数')
            return
        old = self.cfg
        # 令牌防呆：粘贴板带进来的换行/URL/空格会让两台机器令牌对不上（403 且不报因）。
        # 保存时清理并提示；2026-12-23。
        raw_token = self.token_var.get()
        clean_token = raw_token.replace('\r', '').replace('\n', '').strip()
        if clean_token != raw_token or '://' in clean_token or ' ' in clean_token:
            messagebox.showwarning(
                '令牌格式已清理',
                '令牌里检测到换行/空格/URL，已清理为：%r\n令牌只填口令本身，'
                '且两台机器必须填同一个值。' % clean_token)
        self.cfg = {
            'registry': {'url': url, 'token': clean_token},
            'agent': {'httpPort': port, 'bindIp': self.bind_var.get().strip()},
            'backup': old.get('backup', {'keepPerFile': 10}),
            'games': old.get('games', []),
            'ui': {'autoStartAgent': bool(self.autostart_var.get()),
                   'manifestProxy': (self.proxy_var.get().strip()
                                     if hasattr(self, 'proxy_var')
                                     else str((old.get('ui') or {}).get('manifestProxy', '') or ''))},
        }
        save_config(self.cfg)
        self.log('配置已保存：%s' % CONFIG_PATH)
        # registry url/token/port/bind 是 Agent 启动时读取的 → 变了就重启 Agent
        need_restart = (
            old['registry']['url'] != self.cfg['registry']['url']
            or old['registry']['token'] != self.cfg['registry']['token']
            or old['agent'].get('httpPort') != self.cfg['agent']['httpPort']
            or (old['agent'].get('bindIp') or '') != (self.cfg['agent']['bindIp'] or '')
        )
        if need_restart and self.agent_alive():
            self.log('注册中心/端口配置已变更，重启 Agent…')
            self.stop_agent(quiet=True)
            self.root.after(400, self.start_agent)

    def test_connection(self):
        url = norm_registry_url(self.url_var.get())
        token = self.token_var.get()
        if not url:
            messagebox.showwarning('未配置', '请先填写注册中心地址')
            return
        self.log('测试连接 %s …' % url)

        def work():
            base = url
            code, body = http_get(base + '/ping', timeout=5)
            if code != 200:
                self.root.after(0, lambda: self.reg_status_var.set(
                    '注册中心：不可达（%s）' % ('HTTP %s' % code if code else '网络错误')))
                return
            code2, body2 = http_get(base + '/peers?exclude=' + self.dev['deviceId'],
                                    token=token, timeout=5)
            if code2 == 200:
                try:
                    peers = json.loads(body2.decode('utf-8')).get('peers', [])
                    msg = '注册中心：可达 · 令牌有效 · 已注册其他设备 %d 台' % len(peers)
                except Exception:
                    msg = '注册中心：可达 · 令牌有效（peers 解析失败）'
            elif code2 == 403:
                msg = '注册中心：可达 · 令牌无效（403）'
            else:
                msg = '注册中心：可达 · /peers 返回 HTTP %s' % code2
            self.root.after(0, lambda: self.reg_status_var.set(msg))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ agent -----
    def agent_port(self):
        try:
            return int(self.port_var.get())
        except Exception:
            return DEFAULT_HTTP_PORT

    def _refresh_bind_list(self):
        """方案C：列出本机全部可用 IPv4 供用户选同步地址（2026-12-23）。"""
        self._bind_rows = list_ipv4_addrs()
        cur = (self.bind_var.get() or '').strip()
        vals = [ip for ip, _ in self._bind_rows]
        if cur and cur not in vals:
            vals = [cur] + vals  # 旧配置网卡不在列时仍可见可选
        self.bind_combo['values'] = vals
        self._refresh_bind_note()

    def _refresh_bind_note(self):
        cur = (self.bind_var.get() or '').strip()
        alias = next((a for ip, a in self._bind_rows if ip == cur), '')
        if cur and alias:
            self.bind_note_var.set(alias)
        elif cur:
            self.bind_note_var.set(cur + '（不在本机当前网卡列表）')
        else:
            self.bind_note_var.set('空=自动（首个RFC1918）')

    def _probe_agent(self, bind_ip, port):
        # Pure socket probing -- touches NO Tk variables, safe from worker threads.
        # Probes EVERY plausible local address in parallel (see probe_agent).
        return probe_agent(bind_ip, port)[0]

    def agent_alive(self):
        # Main-thread convenience wrapper: reads the Tk port var, then probes.
        # From a worker thread, prefer _probe_agent() with a captured port --
        # reading Tk variables off the main thread is not safe.
        bip = ((self.cfg.get('agent') or {}).get('bindIp') or '').strip()
        return self._probe_agent(bip, self.agent_port())

    def start_agent(self):
        if not os.path.isfile(self.agent_ps1):
            messagebox.showerror('缺少引擎', '找不到 Agent 脚本：%s' % self.agent_ps1)
            return
        if self.agent_alive():
            self.log('Agent 已在端口 %d 上运行' % self.agent_port())
            return
        if not norm_registry_url(self.cfg['registry']['url']) and \
                norm_registry_url(self.url_var.get()):
            # 用界面上尚未保存的地址先保存
            self.save_cfg()
        cmd = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
               '-File', self.agent_ps1,
               '-StateDir', STATE_DIR,
               '-ConfigPath', CONFIG_PATH,
               '-HttpPort', str(self.agent_port()),
               '-BindIp', (self.cfg['agent'].get('bindIp') or '').strip()]
        try:
            self.agent_proc = subprocess.Popen(
                cmd, creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.log('Agent 启动中（端口 %d）…' % self.agent_port())
            p = self.agent_proc
            self.root.after(2500, lambda: self._agent_spawn_check(p))
        except Exception as e:
            messagebox.showerror('启动失败', str(e))

    def _agent_spawn_check(self, p):
        # The Agent can die milliseconds after Popen (e.g. port conflict with an
        # orphaned instance). Without this check the button looks dead: the only
        # feedback was a status-bar line and the label flipped back on next tick.
        # Now: verify liveness, and on death surface the engine log's FATAL line.
        if p is not self.agent_proc:
            return  # superseded by a newer start/stop
        if p.poll() is None:
            self.log('Agent 就绪（端口 %d）' % self.agent_port())
            return
        detail = ''
        for line in reversed(agent_log_tail(STATE_DIR, 40)):
            if 'FATAL' in line or '[ERROR]' in line:
                detail = line.split('] ', 1)[-1].strip()
                break
        msg = 'Agent 启动后立即退出（exit=%s）。' % p.poll()
        if detail:
            msg += '\n日志：%s' % detail
        if '套接字地址' in detail or 'socket address' in detail.lower():
            msg += '\n\n常见原因：端口已被另一个 Agent 实例占用。\n请先关闭旧 GUI 窗口，或结束旧的 powershell(Agent.ps1) 进程后重试。'
        # 2026-12-23：模态弹窗会阻塞主线程（无人值守确认时面板看似卡死）；
        # 完整信息改写日志面板与结果区。
        self.log('Agent 启动失败：%s' % msg.replace('\n', ' '))
        self.result('Agent 启动失败：%s' % (detail or '详见日志面板'))

    @staticmethod
    def port_owner_pid(port):
        """监听 port 的进程 PID（netstat -ano 解析）；找不到或失败返回 None。"""
        try:
            r = subprocess.run(['netstat', '-ano'], capture_output=True,
                               text=True, timeout=10)
            out = r.stdout
            if isinstance(out, bytes):
                out = out.decode('mbcs', 'replace')
            out = out or ''  # 个别环境 stdout 回 None（2026-12-23 机器2 崩 NoneType.splitlines）
        except Exception:
            return None
        want = str(port)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == 'TCP' and parts[3].upper() == 'LISTENING':
                if parts[1].rsplit(':', 1)[-1] == want:
                    try:
                        return int(parts[4])
                    except ValueError:
                        return None
        return None

    def stop_agent_full(self):
        """入口包装：先写一行日志（证明点到了），再进主体；任何异常都落日志。"""
        self.log('停止 Agent：收到点击（%s），开始查端口占用…' % BUILD_TAG)
        try:
            self._stop_agent_full_inner()
        except Exception as e:
            import traceback
            self.log('停止 Agent 异常：%r\n%s' % (e, traceback.format_exc()[-600:]))

    def _stop_agent_full_inner(self):
        """停止 Agent 按钮：先停本 GUI 启动的 Agent；端口仍被外部进程占用时
        （"外部/历史实例"孤儿场景）询问后结束该进程（2026-12-23 加）。
        每个分支都写日志，便于打包版无控制台时远程定位"点了没反应"。"""
        p = self.agent_proc
        self.agent_proc = None
        killed_own = False
        if p and p.poll() is None:
            try:
                p.terminate()
                killed_own = True
                self.log('已停止本 GUI 启动的 Agent')
            except Exception as e:
                self.log('停止本 GUI Agent 失败：%r' % (e,))
        port = self.agent_port()
        self.log('停止 Agent：探测端口 %d 的占用进程…' % port)
        pid = self.port_owner_pid(port)
        if pid is None:
            pid = self._port_owner_pid_ps(port)
            if pid:
                self.log('netstat 未命中，改用 Get-NetTCPConnection 得 PID %d' % pid)
        if pid:
            self.log('端口 %d 被 PID %d 占用，弹窗请求确认…' % (port, pid))
            if messagebox.askyesno(
                    '停止 Agent',
                    '端口 %d 仍被进程 PID %d 占用（外部 Agent）。\n'
                    '结束它之后，若改过配置需点「启动 Agent」按新配置重启。\n'
                    '是否结束？' % (port, pid)):
                try:
                    r = subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                                       capture_output=True, text=True, timeout=10)
                    if r.returncode == 0:
                        self.log('已结束外部 Agent 进程 PID %d' % pid)
                    else:
                        self.log('taskkill 失败 rc=%s：%s'
                                 % (r.returncode, ((r.stderr or '') + (r.stdout or '')).strip()[:200]))
                except Exception as e:
                    self.log('结束外部 Agent 异常：%r' % (e,))
            else:
                self.log('保留外部 Agent（PID %d）' % pid)
        elif killed_own:
            self.log('端口 %d 已空闲' % port)
        else:
            self.log('端口 %d 当前无占用进程（Agent 未运行）' % port)

    @staticmethod
    def _port_owner_pid_ps(port):
        """netstat 解析的兜底：Get-NetTCPConnection 查监听 PID。"""
        try:
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 "(Get-NetTCPConnection -LocalPort %d -State Listen "
                 "-ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess" % int(port)],
                capture_output=True, text=True, timeout=20)
            v = (r.stdout or '').strip()
            return int(v) if v.isdigit() else None
        except Exception:
            return None

    def stop_agent(self, quiet=False):
        p = self.agent_proc
        self.agent_proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                if not quiet:
                    self.log('Agent 已停止')
            except Exception:
                pass
        elif not quiet:
            self.log('本 GUI 没有启动中的 Agent 进程（可能是外部实例在运行）')

    def tick_agent_status(self):
        # The agent probe opens up to 3 blocking sockets (timeout=1 each); when
        # the agent is down, a VPN/blank-hole IP stalls a full second. Running it
        # on the main thread (the old after(0, upd)) made window dragging stutter
        # every 3s. Capture the Tk vars here, probe on a worker thread, and only
        # marshal the cheap label update back to the main thread.
        if not getattr(self, '_agent_probe_busy', False):
            port = self.agent_port()
            bip = ((self.cfg.get('agent') or {}).get('bindIp') or '').strip()
            proc = self.agent_proc
            self._agent_probe_busy = True

            def work():
                try:
                    alive = self._probe_agent(bip, port)
                finally:
                    self._agent_probe_busy = False
                running = bool(proc and proc.poll() is None)

                def upd():
                    if alive:
                        who = '本 GUI 启动' if running else '外部/历史实例'
                        self.agent_status_var.set('Agent：● 运行中（:%d，%s）' % (port, who))
                    elif running:
                        self.agent_status_var.set('Agent：启动中…')
                    else:
                        self.agent_status_var.set('Agent：○ 未运行')
                self.root.after(0, upd)

            threading.Thread(target=work, daemon=True).start()
        self.root.after(3000, self.tick_agent_status)

    # ------------------------------------------------------------- games -----
    def refresh_games(self):
        self.game_tree.delete(*self.game_tree.get_children())
        for g in self.cfg.get('games', []):
            self.game_tree.insert('', 'end', iid=g['key'], values=(
                g.get('key', ''), g.get('version', ''), g.get('savePath', ''),
                '', '是' if g.get('enabled', True) else '否'))
        self.count_game_files()

    def count_game_files(self):
        def work():
            for g in self.cfg.get('games', []):
                p = g.get('savePath', '')
                n = count_files(p) if os.path.isdir(p) else -1
                self.root.after(0, lambda k=g['key'], n=n: self._set_file_count(k, n))
        threading.Thread(target=work, daemon=True).start()

    def _set_file_count(self, key, n):
        try:
            vals = list(self.game_tree.item(key, 'values'))
            vals[3] = str(n) if n >= 0 else '目录不存在'
            self.game_tree.item(key, values=vals)
        except Exception:
            pass

    def _game_dialog(self, title, game=None):
        top = tk.Toplevel(self.root)
        top.title(title)
        top.transient(self.root); top.grab_set()
        top.geometry('520x380')
        top.configure(bg=D_BG)
        frm = ttk.Frame(top)
        frm.pack(fill='both', expand=True, padx=12, pady=10)
        vars_ = {}
        rows = [('游戏标识 key（对端按此匹配，建议英文）：', 'key'),
                ('版本（版本门：与对端一致才同步，如 v38）：', 'version'),
                ('进程名（可选，运行时跳过同步，如 ShadowBlade）：', 'processName')]
        for i, (label, name) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=i, column=0, sticky='w', pady=3)
            v = tk.StringVar(value=(game or {}).get(name, ''))
            vars_[name] = v
            ttk.Entry(frm, textvariable=v, width=44).grid(row=i, column=1, sticky='we', pady=3)
        ttk.Label(frm, text='存档目录：').grid(row=3, column=0, sticky='w', pady=3)
        vpath = tk.StringVar(value=(game or {}).get('savePath', ''))
        ttk.Entry(frm, textvariable=vpath, width=36).grid(row=3, column=1, sticky='we', pady=3)
        ttk.Button(frm, text='浏览…', command=lambda: vpath.set(
            filedialog.askdirectory(initialdir=vpath.get() or None) or vpath.get())
        ).grid(row=3, column=2, padx=4)
        venabled = tk.BooleanVar(value=(game or {}).get('enabled', True))
        ttk.Checkbutton(frm, text='启用该游戏', variable=venabled).grid(row=4, column=1, sticky='w', pady=6)
        ttk.Label(frm, text='附加扫描根（每行一个；解压版游戏所在目录填这里，自动识别一并扫描）：').grid(
            row=5, column=0, columnspan=3, sticky='w', pady=(8, 2))
        vtextra = tk.Text(frm, height=2, bg=D_BG2, fg=D_FG, insertbackground=D_FG,
                          relief='solid', borderwidth=1)
        vtextra.grid(row=6, column=0, columnspan=3, sticky='we', pady=(0, 2))
        vtextra.insert('1.0', '\n'.join(self.cfg.get('scanRoots') or []))

        # 2026-12-23 用户口径：设好存档路径 → 自动识别游戏目录并填进附加扫描根。
        vgd_var = tk.StringVar(value='')

        def _derive_game_dir():
            p = vpath.get().strip()
            if not p or not os.path.isdir(p):
                vgd_var.set('')
                return
            gdir, src = savedetect.guess_game_dir(p)
            if not gdir:
                vgd_var.set('游戏目录：未识别（可手填附加扫描根）')
                return
            lines = [ln.strip() for ln in vtextra.get('1.0', 'end').splitlines() if ln.strip()]
            if gdir not in lines:
                lines.append(gdir)
                vtextra.delete('1.0', 'end')
                vtextra.insert('1.0', '\n'.join(lines))
            vgd_var.set('游戏目录（%s）：%s —— 已填入附加扫描根' % (src, gdir))

        def _derive_scheduled(*_a):
            if getattr(self, '_gdir_after', None):
                self.root.after_cancel(self._gdir_after)
            self._gdir_after = self.root.after(700, _derive_game_dir)

        vpath.trace_add('write', _derive_scheduled)

        def ok():
            key = vars_['key'].get().strip()
            path = vpath.get().strip()
            if not key or not path:
                messagebox.showwarning('信息不完整', 'key 与存档目录必填', parent=top)
                return
            if not os.path.isdir(path):
                messagebox.showwarning('目录不存在', '存档目录不存在：%s' % path, parent=top)
                return
            extra = [ln.strip() for ln in vtextra.get('1.0', 'end').splitlines() if ln.strip()]
            if extra != (self.cfg.get('scanRoots') or []):
                self.cfg['scanRoots'] = extra
                save_config(self.cfg)
            self.root.after(0, top.destroy)
            self.root.after(10, lambda: self._apply_game(key, {
                'key': key,
                'version': vars_['version'].get().strip(),
                'processName': vars_['processName'].get().strip(),
                'savePath': path,
                'enabled': bool(venabled.get()),
            }))

        tk.Label(frm, textvariable=vgd_var, bg=D_BG, fg=D_FG_DIM).grid(
            row=7, column=0, columnspan=3, sticky='w', pady=(6, 0))
        btn_detect = ttk.Button(frm, text='自动识别',
                                command=lambda: self._auto_detect(vars_, vpath, top, btn_detect, vtextra))
        btn_detect.grid(row=8, column=0, sticky='w', pady=8)
        ttk.Button(frm, text='确定', command=ok).grid(row=8, column=1, sticky='e', pady=8)
        frm.columnconfigure(1, weight=1)

    def _auto_detect(self, vars_, vpath, top, btn, vtextra=None):
        """存档目录/元数据自动识别：worker 线程扫描，结果经 after() 回主线程。"""
        # 实时读取扫描根文本框：用户可能刚输入还没点「确定」，此时 self.cfg 里
        # 还是对话框打开时的旧值（2026-12-22 实机 bug：填了扫描根但自动识别没生效）。
        # 读 widget 必须在主线程（Tk 非线程安全），故在起 worker 前读。
        extra = []
        if vtextra is not None:
            extra = [ln.strip() for ln in vtextra.get('1.0', 'end').splitlines() if ln.strip()]
            if extra != (self.cfg.get('scanRoots') or []):
                self.cfg['scanRoots'] = extra
        btn.configure(state='disabled', text='识别中…')
        self.log('开始自动识别存档目录（扫描 Ludusavi 目录、附加扫描根与常见存档点，通常几秒）…')

        def worker():
            try:
                cands, partial = savedetect.detect(
                    roots=extra or None,
                    manifest_cache_path=self._manifest_cache_paths()[0])
                err = None
            except Exception as e:
                cands, partial, err = [], False, e
            self.root.after(0, lambda: self._detect_done(cands, partial, err, vars_, vpath, top, btn))

        threading.Thread(target=worker, daemon=True).start()

    def _detect_done(self, cands, partial, err, vars_, vpath, top, btn):
        try:
            btn.configure(state='normal', text='自动识别')
        except Exception:
            pass
        if err is not None:
            msg = '自动识别失败：%r' % (err,)
            self.log(msg)
            self.result(msg)
            try:
                messagebox.showerror('自动识别失败', str(err), parent=top)
            except Exception:
                pass
            return
        if not cands:
            msg = ('未识别到存档目录%s：已扫描 Ludusavi 配置的目录、附加扫描根、「文档/Saved Games」与'
                   '内置清单表的存档路径模式，未找到疑似存档目录。解压版游戏可把所在目录填进'
                   '「附加扫描根」再点识别；也可手动填写或点浏览。'
                   % ('（扫描未达预算即停）' if partial else ''))
            self.log(msg)
            self.result(msg)
            try:
                messagebox.showinfo('未识别到存档目录', msg, parent=top)
            except Exception:
                pass
            return
        if partial:
            self.log('（注意：扫描达到节点预算提前停止，结果可能不全）')
        if len(cands) == 1:
            self._fill_from_candidate(cands[0], vars_, vpath)
            return
        self._pick_candidate(top, cands, vars_, vpath)

    def _fill_from_candidate(self, c, vars_, vpath):
        filled, skipped = [], []
        for name in ('key', 'version', 'processName'):
            val = c.get(name) or ''
            if not val:
                continue
            if vars_[name].get().strip():
                skipped.append(name)
            else:
                vars_[name].set(val)
                filled.append(name)
        if c.get('savePath'):
            if vpath.get().strip():
                skipped.append('savePath')
            else:
                vpath.set(c['savePath'])
                filled.append('savePath')
        title = c.get('gameName') or os.path.basename(os.path.dirname(c['savePath']))
        msg = '识别到「%s」' % title
        if filled:
            msg += '，已填入：%s' % '、'.join(filled)
        if skipped:
            msg += '；已有值未覆盖：%s' % '、'.join(skipped)
        self.log(msg)
        self.log('  存档目录：%s' % c['savePath'])
        self.result(msg + '\n存档目录：%s' % c['savePath'])

    def _pick_candidate(self, top, cands, vars_, vpath):
        pk = tk.Toplevel(top)
        pk.title('识别结果（%d 个候选）' % len(cands))
        pk.transient(top)
        pk.grab_set()
        pk.geometry('760x340')
        pk.configure(bg=D_BG)
        frm = ttk.Frame(pk)
        frm.pack(fill='both', expand=True, padx=10, pady=8)
        cols = ('game', 'path', 'ver', 'kind')
        tv = ttk.Treeview(frm, columns=cols, show='headings', height=9)
        for cid, txt, w in (('game', '游戏', 170), ('path', '存档目录', 360),
                            ('ver', '版本', 56), ('kind', '类型', 64)):
            tv.heading(cid, text=txt)
            tv.column(cid, width=w, anchor='w')
        for c in cands:
            title = c.get('gameName') or os.path.basename(os.path.dirname(c['savePath']))
            tv.insert('', 'end', values=(title, c['savePath'], c.get('version') or '-',
                                         'Unreal' if c.get('kind') == 'unreal' else '通用'))
        sb = ttk.Scrollbar(frm, orient='vertical', command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        tv.pack(side='left', fill='both', expand=True)

        def chosen(_event=None):
            sel = tv.selection()
            if not sel:
                return
            idx = tv.index(sel[0])
            if 0 <= idx < len(cands):
                self._fill_from_candidate(cands[idx], vars_, vpath)
                pk.destroy()

        tv.bind('<Double-1>', chosen)
        bar = ttk.Frame(pk)
        bar.pack(fill='x', padx=10, pady=(0, 8))
        ttk.Button(bar, text='选用', command=chosen).pack(side='right')
        ttk.Button(bar, text='关闭', command=pk.destroy).pack(side='right', padx=6)

    # ---------------------------------------------------- 清单表更新 ----
    def _manifest_cache_paths(self):
        return manifest_updater.default_cache_paths(APP_DIR)

    def refresh_manifest_label(self):
        """描述当前生效的清单表来源（纯本地判断，不联网）。"""
        try:
            cache, meta_p = self._manifest_cache_paths()
            d = savedetect.default_ludusavi_dir()
            if d and os.path.isfile(os.path.join(d, 'manifest.yaml')):
                self.manifest_var.set('清单表：Ludusavi 本机（随其自动更新）')
            elif os.path.isfile(cache):
                m = manifest_updater.load_meta(meta_p)
                day = (m.get('fetched_at_utc') or '')[:10] or '日期未知'
                self.manifest_var.set('清单表：已更新缓存（%s 拉取）' % day)
            else:
                bm = manifest_updater.read_bundled_meta()
                day = (bm.get('upstream_commit_date_utc') or '')[:10]
                self.manifest_var.set('清单表：随包快照%s' % ('（上游 %s）' % day if day else ''))
        except Exception:
            pass

    def _check_manifest(self, manual):
        """manual=True 按钮立即检查（忽略 24h 节流）；False 启动自动（受节流）。

        联网一律在 worker 线程；任何失败静默沿用当前表，不影响识别/同步。"""
        if getattr(self, '_manifest_checking', False):
            return
        self._manifest_checking = True
        try:
            self.manifest_btn.configure(state='disabled', text='检查中…')
        except Exception:
            pass
        self.manifest_var.set('清单表：正在检查更新…')
        cache, meta_p = self._manifest_cache_paths()
        proxy_raw = (self.proxy_var.get().strip()
                     if hasattr(self, 'proxy_var') else '')
        proxy = manifest_updater.normalize_proxy(proxy_raw)
        if proxy_raw != str((self.cfg.get('ui') or {}).get('manifestProxy', '') or ''):
            self.cfg.setdefault('ui', {})['manifestProxy'] = proxy_raw
            try:
                save_config(self.cfg)
            except Exception:
                pass

        def worker():
            try:
                res = manifest_updater.refresh(cache, meta_p, force=manual,
                                               proxy=proxy)
                err = None
            except Exception as e:
                res, err = {'status': 'error'}, e
            self.root.after(0, lambda: self._check_manifest_done(res, err, manual))

        threading.Thread(target=worker, daemon=True).start()

    def _check_manifest_done(self, res, err, manual):
        self._manifest_checking = False
        try:
            self.manifest_btn.configure(state='normal', text='检查表更新')
        except Exception:
            pass
        st = res.get('status')
        latest = res.get('latest') or {}
        if st == 'updated':
            self.log('游戏清单表已自动更新：上游 %s，%d 条目，来源 %s'
                     % (latest.get('date') or '?', res.get('entries') or 0,
                        res.get('source') or '?'))
        elif st == 'up-to-date':
            if manual:
                self.log('游戏清单表已是最新（上游最近提交 %s）' % (latest.get('date') or '?'))
        elif st == 'throttled':
            pass  # 24h 内自动路径已查过，静默
        elif st == 'offline':
            if manual:
                self.log('连不上更新源（离线/被墙），继续沿用当前清单表；'
                         '被墙时可在「下载代理」填代理地址后重试')
        elif st in ('download-failed', 'verify-failed'):
            self.log('游戏清单表更新失败（%s），继续沿用当前表：%s'
                     % (st, res.get('error') or ''))
        elif manual or err is not None:
            self.log('游戏清单表检查异常：%r' % (err or res.get('error')))
        self.refresh_manifest_label()

    def _apply_game(self, key, game):
        games = [g for g in self.cfg.get('games', []) if g['key'] != key]
        games.append(game)
        self.cfg['games'] = games
        save_config(self.cfg)
        self.refresh_games()
        self.log('游戏 %s 已保存（Agent 每次请求会重读配置，无需重启）' % key)

    def add_game(self):
        self._game_dialog('添加游戏')

    def edit_game(self):
        sel = self.game_tree.selection()
        if not sel:
            messagebox.showinfo('提示', '先在列表中选择一个游戏')
            return
        g = next((x for x in self.cfg['games'] if x['key'] == sel[0]), None)
        if g:
            self._game_dialog('编辑游戏', g)

    def remove_game(self):
        sel = self.game_tree.selection()
        if not sel:
            return
        if messagebox.askyesno('移除', '从同步列表移除 %s？（不会删除存档文件本身）' % sel[0]):
            self.cfg['games'] = [g for g in self.cfg['games'] if g['key'] != sel[0]]
            save_config(self.cfg)
            self.refresh_games()

    def toggle_game(self):
        sel = self.game_tree.selection()
        if not sel:
            return
        for g in self.cfg['games']:
            if g['key'] == sel[0]:
                g['enabled'] = not g.get('enabled', True)
        save_config(self.cfg)
        self.refresh_games()

    # -------------------------------------------------------------- sync -----
    def run_sync(self, dry):
        if self.sync_running:
            return
        url = norm_registry_url(self.cfg['registry']['url'])
        if not url and not norm_registry_url(self.url_var.get()):
            messagebox.showwarning('未配置', '尚未配置注册中心地址')
            return
        if not self.cfg.get('games'):
            messagebox.showwarning('无游戏', '尚未添加任何游戏目录')
            return
        self.sync_running = True
        self.sync_btn.configure(state='disabled')
        self.dry_btn.configure(state='disabled')
        self.log('同步中（%s）…' % ('预演 DryRun' if dry else '立即同步'))

        def work():
            run_id = uuid.uuid4().hex
            cmd = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                   '-File', self.sync_ps1,
                   '-Mode', 'manual',
                   '-StateDir', STATE_DIR,
                   '-ConfigPath', CONFIG_PATH,
                   '-RunId', run_id]
            if dry:
                cmd.append('-DryRun')
            t0 = time.time()
            res_path = os.path.join(STATE_DIR, 'dryrun-last-result.json' if dry else 'last-result.json')
            res_mtime0 = None
            try:
                # 2026-12-23：getmtime 的 OSError 不得让同步线程直接死（面板会永久“同步中”）。
                if os.path.isfile(res_path):
                    try:
                        res_mtime0 = os.path.getmtime(res_path)
                    except OSError:
                        res_mtime0 = -1
                r = subprocess.run(cmd, capture_output=True, timeout=900,
                                   creationflags=CREATE_NO_WINDOW)
                tail = (r.stdout or b'').decode('utf-8', 'replace')[-400:]
                el = time.time() - t0
                self.root.after(0, lambda: self._sync_done(dry, r.returncode, tail, el, res_mtime0, run_id))
            except Exception as e:
                # 2026-12-23：e 在 except 块结束即被清除，闭包引用会 NameError；先落字符串。
                msg = str(e)
                el = time.time() - t0
                self.root.after(0, lambda: self._sync_done(dry, -1, msg, el, res_mtime0, run_id))

        threading.Thread(target=work, daemon=True).start()

    def kill_sync_procs(self, why):
        """结束全部 sync.ps1 powershell 子进程（含旧实例遗留孤儿）。
        2026-12-23 用户口径：关 GUI 与启动 GUI 各扫一波，不留残留。"""
        try:
            sp = os.path.normpath(self.sync_ps1).replace("'", "")
            ps = ("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                  "Where-Object { $_.CommandLine -like ('*' + '%s' + '*') } | "
                  "Select-Object ProcessId | ConvertTo-Json -Compress" % sp)
            r = subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps],
                               capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
            rows = json.loads((r.stdout or b'').decode('utf-8', 'replace') or 'null')
            if not rows:
                return []
            if isinstance(rows, dict):
                rows = [rows]
            killed = []
            for row in rows:
                pid = row.get('ProcessId')
                if not pid:
                    continue
                try:
                    rk = subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                                        capture_output=True, timeout=10,
                                        creationflags=CREATE_NO_WINDOW)
                    if rk.returncode == 0:
                        killed.append(pid)
                    else:
                        self.log('%s：结束 sync.ps1 子进程 PID %s 失败（rc=%s）' % (
                            why, pid, rk.returncode))
                except Exception as e:
                    self.log('%s：结束 sync.ps1 子进程 PID %s 异常：%r' % (why, pid, e))
            if killed:
                self.log('%s：结束 sync.ps1 子进程 %d 个：%s' % (why, len(killed), killed))
            return killed
        except Exception:
            return []

    def _other_gui_pids(self):
        """除本进程及 PyInstaller 引导父进程外，其他 GUI 实例的 PID（多开保护用）。"""
        try:
            ps = ("Get-CimInstance Win32_Process -Filter \"Name='GameSaveP2PSync.exe'\" | "
                  "Select-Object ProcessId | ConvertTo-Json -Compress")
            r = subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps],
                               capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
            rows = json.loads((r.stdout or b'').decode('utf-8', 'replace') or 'null')
            if not rows:
                return []
            if isinstance(rows, dict):
                rows = [rows]
            mine = {os.getpid(), os.getppid()}
            return [row['ProcessId'] for row in rows
                    if row.get('ProcessId') and row['ProcessId'] not in mine]
        except Exception:
            return []

    def cleanup_orphan_sync(self):
        """2026-12-23 启动扫波（用户口径）：先结束全部 sync.ps1 子进程（含旧实例遗留），
        再结束占用端口的残留 Agent，之后 autoStart 逻辑拉起新 Agent。"""
        try:
            others = self._other_gui_pids()
            if others:
                self.log('启动扫波：检测到另一 GUI 实例（PID %s），跳过清理（不杀它的 sync/Agent）' % (others,))
                return
            self.kill_sync_procs('启动扫波')
            port = self.agent_port()
            pid = self.port_owner_pid(port) or self._port_owner_pid_ps(port)
            if pid and pid != os.getpid():
                rk = subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                                    capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
                if rk.returncode == 0:
                    self.log('启动扫波：已结束端口 %d 残留 Agent PID %d' % (port, pid))
                else:
                    self.log('启动扫波：结束端口 %d 残留 Agent PID %d 失败（rc=%s）' % (
                        port, pid, rk.returncode))
        except Exception as e:
            self.log('启动扫波异常：%r' % (e,))

    def _sync_done(self, dry, code, tail, elapsed=0.0, res_mtime0=None, run_id=None):
        self.sync_running = False
        self.sync_btn.configure(state='normal')
        self.dry_btn.configure(state='normal')
        text = []
        res_path = os.path.join(STATE_DIR, 'dryrun-last-result.json' if dry else 'last-result.json')
        # 2026-12-23：只认本轮写出的结果；锁忙早退/崩溃时旧文件不得冒充本轮（曾误报 pushed=69）。
        # 本轮带 run_id 时以结果文件里的 runId 为准（mtime 判不出“另一轮刚好同时写出”）。
        fresh = False
        if code == 0 and os.path.isfile(res_path):
            try:
                if run_id:
                    with open(res_path, encoding='utf-8') as f0:
                        fresh = (json.load(f0).get('runId') == run_id)
                else:
                    fresh = (res_mtime0 is not None and res_mtime0 != -1
                             and os.path.getmtime(res_path) != res_mtime0)
            except Exception:
                fresh = False
        if code == 0 and fresh:
            try:
                with open(res_path, encoding='utf-8') as f:
                    s = json.load(f)
                text.append('时间 %s · 模式 %s · 预演 %s · 设备 %s · 对端 %d 台 · 耗时 %.1f s' % (
                    s.get('ts', '?')[:19].replace('T', ' '), s.get('mode', '?'),
                    '是' if s.get('dryRun') else '否', s.get('device', '?'),
                    len(s.get('peersSeen') or []), float(s.get('elapsed') or elapsed)))
                for g in s.get('games') or []:
                    text.append('  [%s ← %s] 拉取 %s 个文件，备份 %s 个，推送 %s 个' % (
                        g.get('key', '?'), g.get('peer', '?'),
                        g.get('pulled', 0), g.get('backedUp', 0), g.get('pushed', 0)))
                pfiles = s.get('pushedFiles') or []
                if pfiles:
                    text.append('  已推送文件 %d 个：' % len(pfiles))
                    for pf in pfiles:
                        text.append('   → %s  [%s] %s (%s 字节)' % (
                            pf.get('peer', '?'), pf.get('gameKey', '?'),
                            pf.get('rel', '?'), pf.get('size', 0)))
                errs = s.get('errors') or []
                if errs:
                    text.append('  错误 %d 条：' % len(errs))
                    for e in errs[:10]:
                        text.append('   - %s' % e)
                else:
                    text.append('  无错误')
            except Exception as e:
                text.append('last-result.json 解析失败：%s' % e)
        elif code == 0:
            text.append('（本轮未写出结果文件，可能提前退出：锁被占用或脚本早退）')
        else:
            text.append('（本轮失败，无结果文件；退出码 %s）' % code)
        if code != 0:
            text.append('sync.ps1 退出码 %s，输出尾部：\n%s' % (code, tail))
        self.result('\n'.join(text))
        self.log('同步完成（%s），详情见下方' % ('预演' if dry else '正式'))

    def show_log(self):
        import glob
        logs = sorted(glob.glob(os.path.join(STATE_DIR, 'logs', 'sync-*.log')))
        if not logs:
            self.result('（暂无日志：%s）' % os.path.join(STATE_DIR, 'logs'))
            return
        try:
            with open(logs[-1], encoding='utf-8', errors='replace') as f:
                lines = f.readlines()[-60:][::-1]  # 倒序：最新在前
            self.result(''.join(lines).strip() or '（日志为空）')
        except Exception as e:
            self.result('读取日志失败：%s' % e)

    # ------------------------------------------------------------- peers -----
    def refresh_self_row(self):
        pass  # self row rendered inside tick_peers

    def tick_peers(self):
        self.tick_peers_now()
        self.root.after(10000, self.tick_peers)

    def tick_peers_now(self):
        url = norm_registry_url(self.cfg['registry']['url']) or norm_registry_url(self.url_var.get())
        token = self.token_var.get() or self.cfg['registry']['token']
        if not url:
            return
        # Capture Tk vars on the main thread; the worker below must not touch them.
        port = self.agent_port()
        bip = ((self.cfg.get('agent') or {}).get('bindIp') or '').strip()

        def work():
            code, body = http_get(url + '/peers?exclude=' + self.dev['deviceId'],
                                  token=token, timeout=5)
            rows = []
            if code == 200:
                try:
                    peers = json.loads(body.decode('utf-8')).get('peers', [])
                except Exception:
                    peers = []
                for p in peers:
                    host = p.get('host', '')
                    pport = p.get('httpPort', 0)
                    online = False
                    if host and pport:
                        c, _b = http_get('http://%s:%s/ping' % (host, pport), timeout=2)
                        online = (c == 200)
                    rows.append((
                        p.get('deviceName') or p.get('deviceId', '?'),
                        '%s:%s' % (host, pport) if host else '-',
                        '在线' if online else '离线',
                        ago_text(p.get('lastSeenUtc', '')),
                        'online' if online else 'offline',
                    ))
            # 本机行
            self_online = self._probe_agent(bip, port)
            rows.insert(0, (
                '%s（本机）' % self.dev['deviceName'],
                '127.0.0.1:%d' % port,
                '在线' if self_online else '离线',
                '-', 'self' if self_online else 'offline'))
            self.root.after(0, lambda: self._render_peers(rows, code))

        threading.Thread(target=work, daemon=True).start()

    def _render_peers(self, rows, code):
        self.peer_tree.delete(*self.peer_tree.get_children())
        for r in rows:
            self.peer_tree.insert('', 'end', values=r[:4], tags=(r[4],))
        if code == 200:
            n_on = sum(1 for r in rows if r[2] == '在线')
            self.reg_status_var.set('注册中心：可达 · 设备 %d 台（在线 %d）' % (len(rows), n_on))
        elif code == 403:
            self.reg_status_var.set('注册中心：可达 · 令牌无效（403）')
        elif code is not None:
            self.reg_status_var.set('注册中心：/peers 返回 HTTP %s' % code)

    # ------------------------------------------------------------- close -----
    def on_close(self):
        # 2026-12-23 用户口径：关 GUI 自动关 Agent 和 sync.ps1，不留残留、不弹确认。
        others = self._other_gui_pids()
        if others:
            self.log('退出：检测到另一 GUI 实例（PID %s），不清理共享 sync.ps1（避免打断它的同步）' % (others,))
        else:
            self.kill_sync_procs('退出')
        p = self.agent_proc
        self.agent_proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                self.log('退出：已停止本 GUI 启动的 Agent')
            except Exception as e:
                self.log('退出：停止本 GUI Agent 失败：%r' % (e,))
        port = self.agent_port()
        pid = self.port_owner_pid(port) or self._port_owner_pid_ps(port)
        if pid and others:
            self.log('退出：端口 %d 由另一 GUI 实例（PID %s）的 Agent 占用，保留不动' % (port, others))
        elif pid:
            try:
                r = subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    self.log('退出：已结束端口 %d 占用进程 PID %d' % (port, pid))
                else:
                    self.log('退出：结束端口 %d 占用进程 PID %d 失败（rc=%s）' % (
                        port, pid, r.returncode))
            except Exception as e:
                self.log('退出：结束端口占用进程异常：%r' % (e,))
        self.root.destroy()


def apply_dark_theme(root):
    """深色（黑）主题：clam 基底 + 全局样式配置。
    ttk 组件由样式统一着色；root/Toplevel 自身背景需单独 configure；
    messagebox/filedialog 为系统原生对话框，跟随系统主题，不改动。"""
    style = ttk.Style(root)
    try:
        style.theme_use('clam')
    except tk.TclError:
        pass
    root.configure(bg=D_BG)
    style.configure('.', background=D_BG, foreground=D_FG,
                    fieldbackground=D_BG3, bordercolor=D_BORDER,
                    lightcolor=D_BG2, darkcolor=D_BG2)
    style.configure('TFrame', background=D_BG)
    style.configure('TLabelframe', background=D_BG, foreground=D_FG, bordercolor=D_BORDER)
    style.configure('TLabelframe.Label', background=D_BG, foreground=D_FG)
    style.configure('TLabel', background=D_BG, foreground=D_FG)
    style.configure('TButton', background=D_BG3, foreground=D_FG, bordercolor=D_BORDER)
    style.map('TButton',
              background=[('active', '#3a3a3a'), ('pressed', '#454545'), ('disabled', '#1a1a1a')],
              foreground=[('disabled', '#666666')])
    style.configure('TEntry', fieldbackground=D_BG3, foreground=D_FG,
                    insertcolor=D_FG, bordercolor=D_BORDER)
    style.map('TEntry', bordercolor=[('focus', '#3b82f6')])
    style.configure('TCheckbutton', background=D_BG, foreground=D_FG)
    style.map('TCheckbutton', background=[('active', D_BG)])
    style.configure('TSeparator', background=D_BORDER)
    style.configure('Treeview', background=D_BG2, fieldbackground=D_BG2,
                    foreground=D_FG, bordercolor=D_BORDER)
    style.configure('Treeview.Heading', background=D_BG3, foreground=D_FG, bordercolor=D_BORDER)
    style.map('Treeview',
              background=[('selected', D_SEL)], foreground=[('selected', '#ffffff')])
    style.map('Treeview.Heading', background=[('active', D_BG2)])
    style.configure('TScrollbar', background=D_BG3, troughcolor=D_BG,
                    bordercolor=D_BG, arrowcolor=D_FG)
    style.configure('TCombobox', fieldbackground=D_BG3, background=D_BG3,
                    foreground=D_FG, arrowcolor=D_FG, bordercolor=D_BORDER)
    style.map('TCombobox', fieldbackground=[('readonly', D_BG3)])


BUILD_TAG = '2026-12-23 同步地址可选版(方案C)'


def _gss_tail_match(line):
    # 2026-12-23: which log-file lines get mirrored into the GUI panel: agent
    # receive/serve events + every WARN/ERROR (peer NOT-OK, rejects, pull/push fails).
    if '[WARN]' in line or '[ERROR]' in line:
        return True
    return any(k in line for k in ('PUT received', 'put rejected', 'BACKUP pre-put',
                                   'served manifest', 'served file',
                                   'PUSHED ', 'DRYRUN would push '))


def main():
    root = tk.Tk()
    try:
        apply_dark_theme(root)
    except Exception:
        pass
    app = App(root)
    app.log('GUI 启动（%s）。日志面板若连这行都没有＝运行的不是本包。' % BUILD_TAG)
    import threading as _th
    app.cleanup_orphan_sync()
    _tail = _th.Thread(target=app._tail_log_loop, daemon=True)
    _tail.start()
    root.mainloop()


if __name__ == '__main__':
    main()