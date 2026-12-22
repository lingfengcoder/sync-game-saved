"""GUI dialog smoke test: _game_dialog must construct all child widgets.

Regression guard for the `ttk.Frame(top, padx=...)` TclError ("unknown
option -padx") shipped since v2: the add/edit-game dialog crashed at
construction and was left as an empty dark shell (exception invisible in
the windowed EXE). Runs with an isolated APPDATA so the real config and
agent are untouched. Exit 0 = PASS, non-zero = FAIL with reason.
"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix='gss-dialog-smoke-')
os.environ['APPDATA'] = TMP
os.environ['LOCALAPPDATA'] = TMP
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import tkinter as tk  # noqa: E402
import gui  # noqa: E402


def fail(msg):
    print('FAIL: %s' % msg)
    sys.exit(1)


def check_dialog(label, open_fn, min_labels=4):
    open_fn()
    root_update()
    tops = [w for w in ROOT.winfo_children() if isinstance(w, tk.Toplevel)]
    if len(tops) != 1:
        fail('%s dialog: expected 1 Toplevel, got %d' % (label, len(tops)))
    dlg = tops[0]
    kids = dlg.winfo_children()
    if not kids:
        fail('%s dialog: no child widgets (empty-shell regression)' % label)
    for w in kids:
        if not w.winfo_ismapped():
            fail('%s dialog: child %s unmapped' % (label, w.winfo_class()))
        if w.winfo_width() <= 0 or w.winfo_height() <= 0:
            fail('%s dialog: child %s has zero size' % (label, w.winfo_class()))
    frames = [w for w in kids if w.winfo_class() == 'TFrame']
    if not frames:
        fail('%s dialog: no TFrame container' % label)
    inner = frames[0].winfo_children()
    labels = [w for w in inner if w.winfo_class() == 'TLabel']
    if len(labels) < min_labels:
        fail('%s dialog: expected >=%d labels, got %d' % (label, min_labels, len(labels)))
    entries = [w for w in inner if w.winfo_class() == 'TEntry']
    if len(entries) < 4:
        fail('%s dialog: expected >=4 entries, got %d' % (label, len(entries)))
    buttons = [w for w in inner if w.winfo_class() == 'TButton']
    btexts = [str(w.cget('text')) for w in buttons]
    if not any('自动识别' in t for t in btexts):
        fail('%s dialog: missing auto-detect button (got %r)' % (label, btexts))
    dlg.destroy()
    root_update()


ROOT = None


def root_update():
    ROOT.update_idletasks()
    ROOT.update()


def main():
    global ROOT
    ROOT = tk.Tk()
    try:
        gui.apply_dark_theme(ROOT)
    except Exception as e:
        fail('apply_dark_theme raised: %r' % e)
    app = gui.App(ROOT)
    root_update()

    check_dialog('add', lambda: app.add_game())
    check_dialog('edit', lambda: app._game_dialog(
        'edit', {'key': 'k', 'version': 'v1', 'processName': '',
                 'savePath': TMP, 'enabled': True}))

    ROOT.destroy()
    print('PASS: add/edit dialogs construct all widgets (labels, entries mapped)')
    sys.exit(0)


if __name__ == '__main__':
    main()