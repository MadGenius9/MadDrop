"""Light/dark switch: fast, and nothing left in the old colours (Linux + Xvfb, no servers needed).

    xvfb-run python tests/gui_theme.py

Opens three tabs and a 2000-file PC folder, switches the theme and checks:
- the switch does not reload the file lists (they keep their rows and selection);
- every CustomTkinter widget, shown or hidden, ends up in the new mode;
- a tab shown right after a switch is already fully recoloured;
- the time of each switch (printed; fails above MAX_MS)."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import moddrop_gui as g   # noqa: E402

from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import \
    AppearanceModeTracker as T   # noqa: E402

MAX_MS = 400
results = []


def check(name, ok, extra=''):
    results.append(bool(ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.update()
        time.sleep(0.002)


def wrong(widgets_of=None):
    want = 1 if app.mode == 'dark' else 0
    out = []
    for cb in T.callback_list:
        w = getattr(cb, '__self__', None)
        if w is None or (widgets_of is not None and not str(w).startswith(widgets_of)):
            continue
        if getattr(w, '_CTkAppearanceModeBaseClass__appearance_mode', want) != want:
            out.append(w)
    return out


D = Path(tempfile.mkdtemp(prefix='maddrop_theme_'))
folder = D / 'pc'
folder.mkdir()
for i in range(2000):
    (folder / f'f{i:04d}.xml').write_text('x')
app = g.App(D / 'p.json')
pump(0.3)
app.local_go(str(folder))
first_tab = app.cur
for _ in range(2):
    app.new_session(show_card=False)
pump(0.3)
app.select_session(first_tab)
pump(0.3)
tree = app.local.tree
tree.selection_set(tree.get_children()[5])
rows_before = tree.get_children()

times = []
for _ in range(4):
    t0 = time.perf_counter()
    app.toggle_theme()
    app.update_idletasks()
    times.append((time.perf_counter() - t0) * 1000)
    pump(0.3)
check('switching does not reload the file lists (rows and selection kept)',
      tree.get_children() == rows_before and tree.selection() == (rows_before[5],))
check('every widget, shown or hidden, has the new colours', not wrong(), f'{len(wrong())} wrong')

app.toggle_theme()
other = app.sessions[1]
app.select_session(other)          # straight away, before the background batches ran
app.update_idletasks()
left = wrong(str(other.remote))
check('a tab shown right after a switch is already fully recoloured', not left, f'{len(left)} wrong')
check(f'each switch under {MAX_MS} ms', max(times) < MAX_MS, ', '.join(f'{t:.0f} ms' for t in times))
# The icon. On Windows CustomTkinter puts its own blue icon on every window ~200 ms after it opens,
# unless the program already set one with iconbitmap. Run from the source files there used to be
# no .ico to set, so the blue icon won. Simulated here: the icon code believes it is on Windows,
# and CustomTkinter's 200 ms routine is run by hand.
import types                                     # noqa: E402
import moddrop_theme as th                       # noqa: E402
from moddrop_widgets import Dialog               # noqa: E402

real_sys = th.sys
th.sys = types.SimpleNamespace(platform='win32')
set_icons = []
for cls in (type(app), Dialog):
    orig = cls.iconbitmap

    def spy(self, bitmap=None, default=None, _orig=orig):
        set_icons.append(os.path.basename(str(default or bitmap)))
        try:
            return _orig(self, bitmap, default)
        except Exception:
            return None                          # an .ico cannot be shown on Linux - fine here
    cls.iconbitmap = spy
try:
    app._iconbitmap_method_called = False        # as if the main window had just opened
    th.apply_icon(app)
    dlg = Dialog(app, 'Test', 300)               # a dialog sets its icon while it opens
    for w in (app, dlg):
        w._windows_set_titlebar_icon()           # what CustomTkinter runs ~200 ms after opening
    pump(1.0)
finally:
    th.sys = real_sys
check('the MadDrop icon is set, never CustomTkinter\'s blue one (main window and dialogs)',
      set_icons and all(n.startswith('maddrop') for n in set_icons), sorted(set(set_icons)))
try:
    dlg.destroy()
except Exception:
    pass

app.destroy()
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
