# gui-smoke.py - instantiate the GUI app headlessly-ish, run 2s, exit clean.
# Verifies: module imports, UI builds, config/device/engine wiring works.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
import gui


def main():
    root = tk.Tk()
    app = gui.App(root)

    def done():
        print('SMOKE OK')
        print('  config :', gui.CONFIG_PATH)
        print('  state  :', gui.STATE_DIR)
        print('  engine :', app.engine_root)
        print('  device :', app.dev['deviceName'], app.dev['deviceId'])
        print('  games  :', len(app.cfg.get('games', [])))
        root.destroy()

    root.after(2000, done)
    root.mainloop()


if __name__ == '__main__':
    main()