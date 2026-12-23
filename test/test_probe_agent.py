#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_probe_agent.py - 回归：多地址并行探测（2026-12-22"启动Agent没反应"bug）。

旧 _probe_agent 只取 getaddrinfo 的第一个非环回 IPv4；本机 PowerShell
Get-NetIPAddress（Resolve-GssBindIp）却把 Agent 绑到另一个地址，导致 GUI
对活着的 Agent 误判"未运行"，start_agent 反复拉起撞端口即死的重复实例。
"""
import os
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('APPDATA', tempfile.mkdtemp(prefix='gss-probe-appdata-'))
import gui  # noqa: E402  （gui.py 有 __main__ 守卫，import 不会弹窗）

FAILS = []


def check(name, cond, info=''):
    ok = bool(cond)
    print(('  ok   ' if ok else '  FAIL ') + name + (('  ' + repr(info)) if (info and not ok) else ''))
    if not ok:
        FAILS.append(name)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    port = free_port()

    print('[1] 无监听 -> False')
    hit, hits = gui.probe_agent('', port)
    check('空端口 False', not hit, hits)

    print('[2] 127.0.0.1 监听 -> True')
    srv = socket.socket()
    srv.bind(('127.0.0.1', port))
    srv.listen(1)
    hit, hits = gui.probe_agent('', port)
    check('环回命中', hit and '127.0.0.1' in hits, hits)
    srv.close()

    print('[3] 监听在"非第一个"本机 IPv4 上 -> True（回归主用例）')
    addrs = [a for a in gui.agent_probe_addrs('') if not a.startswith('127.')]
    bound, srv2 = None, None
    for a in reversed(addrs):  # 优先绑枚举序最后一个——旧代码只探第一个，必漏
        try:
            s = socket.socket()
            s.bind((a, port))
            s.listen(1)
            bound, srv2 = a, s
            break
        except OSError:
            continue
    check('能绑上一个非环回地址', bound is not None, addrs)
    if bound:
        t0 = time.time()
        hit, hits = gui.probe_agent('', port)
        dt = time.time() - t0
        check('探到非首地址监听', hit and bound in hits, (bound, hits))
        check('并行耗时 <= 2.5s', dt <= 2.5, round(dt, 2))
        srv2.close()

    print('[4] agent_log_tail 读取最新 sync-*.log')
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, 'logs'))
        with open(os.path.join(td, 'logs', 'sync-20990101.log'), 'w', encoding='utf-8') as f:
            f.write('x\n2099-01-01 00:00:00.000 [ERROR] agent FATAL: boom\n')
        tail = gui.agent_log_tail(td)
        check('tail 含 FATAL 行', any('FATAL' in l for l in tail), tail)
        check('无目录 -> []', gui.agent_log_tail(os.path.join(td, 'nope')) == [])

    print('[5] list_ipv4_addrs 列出本机全部可用 IPv4（方案C 选地址）')
    rows = gui.list_ipv4_addrs()
    check('非空且格式正确', bool(rows) and all(
        '.' in ip and not ip.startswith(('127.', '169.254.')) and alias
        for ip, alias in rows), rows)
    check('无重复 ip', len({ip for ip, _ in rows}) == len(rows), rows)

    print()
    if FAILS:
        print('FAIL: %d 项未过: %s' % (len(FAILS), FAILS))
        sys.exit(1)
    print('ALL PASS')


if __name__ == '__main__':
    main()