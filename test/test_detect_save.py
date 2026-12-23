#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""savedetect 回归测试（fixture 驱动，不依赖真机状态；exit 0 = PASS）。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import savedetect  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print('  ok  %s' % msg)
    else:
        FAILURES.append(msg)
        print('  FAIL %s' % msg)


def setup_fixture():
    root = tempfile.mkdtemp(prefix='gss-detect-')

    def mk(rel):
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write('x')

    # Unreal 风格游戏（Saved 在根下第 5 层，仿 PBZ 布局）
    mk(r'GameA v12 整合版\g1\g2\ProjX\Saved\Cache\shader.bin')
    mk(r'GameA v12 整合版\g1\g2\ProjX\Saved\SaveGames\Steam\uid1\a.sav')
    mk(r'GameA v12 整合版\g1\g2\ProjX\Saved\SaveGames\uid2\b.sav')
    mk(r'GameA v12 整合版\g1\g2\ProjX\platform\steam\ProjX.exe')
    mk(r'GameA v12 整合版\g1\g2\ProjX\data\readme.txt')
    # 通用存档目录名游戏
    mk(r'GameB\Saves\level.dat')
    mk(r'GameB\Saves\config.json')
    # 应被剪枝/忽略的垃圾
    mk(r'junkdir\$RECYCLE.BIN\disk0\save.sav')
    mk(r'cachedir\Cache\deep\save.dat')
    # 迷你 manifest（含 cloud.steam: true 干扰项与 steamExtra 退路）
    mani = os.path.join(root, 'mini-manifest.yaml')
    with open(mani, 'w', encoding='utf-8') as f:
        f.write(
            '---\n'
            'Game A Deluxe:\n'
            '  files:\n'
            '    "<base>/ProjX/Saved/*.sav":\n'
            '      tags:\n'
            '        - save\n'
            '  steam:\n'
            '    id: 1234567\n'
            'Other Game:\n'
            '  files:\n'
            '    "<base>/Whatever/Data/*.dat":\n'
            '      tags:\n'
            '        - save\n'
            '  cloud:\n'
            '    steam: true\n'
            '  id:\n'
            '    steamExtra:\n'
            '      - 7654321\n')
    # 迷你 ludusavi config
    lud = os.path.join(root, 'ludusavi-fake')
    os.makedirs(lud, exist_ok=True)
    with open(os.path.join(lud, 'config.yaml'), 'w', encoding='utf-8') as f:
        f.write('backup:\n  path: "C:\\\\bk\\\\root"\nroots:\n'
                '  - store: microsoft\n    path: "C:/Program Files/WindowsApps"\n')
    return root, mani, lud


def main():
    root, mani, lud = setup_fixture()

    print('[1] 标记扫描（无 ludusavi/manifest）')
    cands, partial = savedetect.detect(roots=[root], use_ludusavi=False)
    check(not partial, '小 fixture 不应触发预算截断')
    check(len(cands) == 2, '候选数=2（unreal+generic），实际=%d' % len(cands))
    paths = [c['savePath'] for c in cands]
    check(all('RECYCLE' not in p and 'cachedir' not in p for p in paths),
          '垃圾目录被剪枝: %s' % paths)
    unreal = next((c for c in cands if c['kind'] == 'unreal'), None)
    generic = next((c for c in cands if c['kind'] == 'generic'), None)
    check(unreal is not None, '存在 unreal 候选')
    check(generic is not None, '存在 generic 候选')
    if unreal:
        check(unreal['savePath'].endswith('SaveGames'),
              'unreal 候选取 Saved/SaveGames 而非 Saved: %s' % unreal['savePath'])
        check(unreal['score'] == 100, 'unreal 分数=100')
        check(unreal['version'] == 'v12', 'version 推断=v12，实际=%r' % unreal['version'])
        check(unreal['processName'] == 'ProjX',
              'processName=ProjX，实际=%r' % unreal['processName'])
        check(unreal['key'] == 'projx', 'key=projx，实际=%r' % unreal['key'])
        check(os.path.isfile(unreal['exePath']), 'exePath 指向真实 exe')
    if generic:
        check(generic['score'] == 60, 'generic 分数=60')
        check(generic['savePath'].endswith('Saves'), 'generic 候选=Saves 目录')

    print('[2] manifest 富化')
    cands2, _ = savedetect.detect(roots=[root], use_ludusavi=False, manifest_path=mani)
    u2 = next((c for c in cands2 if c['kind'] == 'unreal'), None)
    check(u2 is not None and u2['gameName'] == 'Game A Deluxe',
          '特征段 ProjX 挂到游戏名，实际=%r' % (u2 or {}).get('gameName'))
    check(u2 is not None and u2['steamId'] == '1234567',
          'steamId=1234567（steam: id 优先），实际=%r' % (u2 or {}).get('steamId'))
    g2 = next((c for c in cands2 if c['kind'] == 'generic'), None)
    check(g2 is not None and not g2['gameName'],
          '无特征段的候选不挂错游戏名，实际=%r' % (g2 or {}).get('gameName'))

    print('[3] 预算截断')
    cands3, partial3 = savedetect.detect(roots=[root], budget=2, use_ludusavi=False)
    check(partial3, 'budget=2 应报 partial=True')
    check(isinstance(cands3, list), '截断时仍返回列表')

    print('[4] ludusavi config 解析')
    bp, rts = savedetect.load_ludusavi(lud)
    check(bp == 'C:\\bk\\root', 'backup.path 解析，实际=%r' % bp)
    check('C:/Program Files/WindowsApps' in rts, 'roots 解析，实际=%r' % rts)

    print('[5] key_from / project_name 单元')
    check(savedetect.key_from('ProjectPBZ') == 'pbz', 'ProjectPBZ→pbz')
    check(savedetect.key_from('PBZ') == 'pbz', 'PBZ→pbz')
    check(savedetect.key_from('My Game!') == 'my-game', 'My Game!→my-game')
    fake = {'savePath': os.path.join(root, 'X', 'ProjY', 'Saved', 'SaveGames')}
    check(savedetect.project_name(fake) == 'ProjY', '剥标记层得项目目录名')

    print('[6] 附加扫描根发现解压版结构')
    extra = os.path.join(root, 'ZZZ_EXTRA_ROOT')
    sg = os.path.join(extra, 'GameX', 'ProjectZZZ', 'Saved', 'SaveGames')
    os.makedirs(sg)
    open(os.path.join(sg, 'slot.sav'), 'wb').close()
    cands6, _ = savedetect.detect(roots=[extra], budget=5000, use_ludusavi=False)
    u6 = [c for c in cands6 if c['savePath'].lower().endswith('savegames')]
    check(u6 and u6[0]['score'] == 100 and u6[0]['kind'] == 'unreal',
          '附加扫描根下 Saved/SaveGames 应 100 分命中，实际=%r' % (u6 or cands6))

    print('[7] _enrich 不把用户名段当游戏特征')
    fc = [{'savePath': os.path.join('C:\\Users', os.environ.get('USERNAME', 'x'),
                                    'AppData', 'Local', 'Temp', 't1', 'FakeGame',
                                    'ProjX', 'Saved', 'SaveGames'),
           'gameName': '', 'steamId': ''}]
    savedetect._enrich(fc, [('Woodle Tree Adventures',
                             {'administrator', 'woodle', 'tree'}, '495350')])
    check(not fc[0]['gameName'], '用户名段不得命中游戏名，实际=%r' % fc[0]['gameName'])

    print('[8] _enrich 不把结构段（temp/saved 等）当游戏特征')
    fc8 = [{'savePath': 'C:\\Users\\someone\\AppData\\Local\\Temp\\t1\\G\\Saved\\SaveGames',
            'gameName': '', 'steamId': ''}]
    savedetect._enrich(fc8, [('2-in-1 Fluid Intelligence',
                              {'temp', 'default', 'leveldb'}, '2388880')])
    check(not fc8[0]['gameName'], '结构段不得命中游戏名，实际=%r' % fc8[0]['gameName'])

    print('[8] guess_game_dir 剥惯例层得游戏目录')
    import tempfile as _tf
    import shutil as _sh
    _root = _tf.mkdtemp()
    _tree = os.path.join(_root, 'g', 'YZR', 'PBZ', 'ProjectPBZ', 'Saved', 'SaveGames')
    os.makedirs(_tree)
    try:
        g1, s1 = savedetect.guess_game_dir(_tree)
        check(g1 == os.path.join(_root, 'g', 'YZR', 'PBZ'),
              'PBZ 例应得 PBZ 根，got %r' % g1)
    finally:
        _sh.rmtree(_root, ignore_errors=True)
    g2, _ = savedetect.guess_game_dir(
        os.path.join('C:', os.sep, 'Users', 'x', 'Documents', 'Call of Duty', 'players'))
    check(g2 is None, '非惯例目录不应猜，got %r' % g2)

    if FAILURES:
        print('FAIL: %d 项未过' % len(FAILURES))
        sys.exit(1)
    print('PASS: savedetect 全部检查通过')
    sys.exit(0)


if __name__ == '__main__':
    main()