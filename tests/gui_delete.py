"""Ctrl+A and deleting, in the real window (Linux + Xvfb). Starts its own FTP server.

    xvfb-run python tests/gui_delete.py

- Ctrl+A selects everything in the folder (not '..'), on the PC side and the server side;
  in a text box it still selects the text.
- Deleting on the PC runs in the background: the window keeps working while Windows moves a
  big folder to the Recycle Bin (simulated here as a 3-second delete).
- Deleting on the server is a job with progress in the Transfers panel; the list refreshes."""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pyftpdlib.authorizers import DummyAuthorizer   # noqa: E402
from pyftpdlib.handlers import FTPHandler           # noqa: E402
from pyftpdlib.servers import ThreadedFTPServer     # noqa: E402

import mod_tools as mt                              # noqa: E402
import moddrop_gui as g                             # noqa: E402

results = []


def check(name, ok, extra=''):
    results.append(bool(ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


D = Path(tempfile.mkdtemp(prefix='maddrop_del_'))
root = D / 'ftproot'
for i in range(150):
    p = root / 'Mods' / 'OldMod' / f'sub{i % 5}'
    p.mkdir(parents=True, exist_ok=True)
    (p / f'f{i}.xml').write_text('x')
for i in range(3):
    (root / 'Mods' / f'loose{i}.txt').write_text('y')
auth = DummyAuthorizer()
auth.add_user('u', 'p', str(root), perm='elradfmwMT')
srv = ThreadedFTPServer(('127.0.0.1', 0), type('H', (FTPHandler,), {'authorizer': auth,
                                                                      'passive_ports': range(38600, 39200)}))
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.socket.getsockname()[1]

pc = D / 'pc'
for i in range(40):
    (pc / 'Stuff').mkdir(parents=True, exist_ok=True)
    (pc / 'Stuff' / f's{i}.txt').write_text('z')
(pc / 'a.txt').write_text('a')

app = g.App(D / 'p.json')
app.choose = lambda *a, **k: True
stalls = []
last = [time.perf_counter()]


def beat():
    now = time.perf_counter()
    stalls.append(now - last[0])
    last[0] = now
    app.after(10, beat)


def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.update()
        time.sleep(0.005)


def wait(cond, sec):
    end = time.time() + sec
    while time.time() < end:
        pump(0.05)
        if cond():
            return True
    return False


def ctrl_a(widget):
    widget.focus_force()
    pump(0.1)
    widget.event_generate('<Control-a>')
    pump(0.1)


pump(0.3)
# --- Ctrl+A on the PC side
app.local_go(str(pc))
pump(0.3)
app.active_pane = 'local'
ctrl_a(app.local.tree)
sel = app.local.tree.selection()
check('Ctrl+A on the PC side selects everything except ".."', len(sel) == 2 and '..' not in sel, sel)

# --- Ctrl+A in a text box still selects the text, not the files
app.local.tree.selection_set(())
app.local.filter_entry.insert(0, 'abc')
ctrl_a(app.local.filter_entry)
check('Ctrl+A in a text box selects the text, not the files', app.local.tree.selection() == ())
app.local.clear_filter()
pump(0.2)

# --- PC delete in the background (a slow Recycle Bin)
real_recycle = mt.recycle


def slow_recycle(paths):
    time.sleep(3)
    real_recycle(paths)


mt.recycle = slow_recycle
app.active_pane = 'local'
ctrl_a(app.local.tree)
stalls.clear()
last[0] = time.perf_counter()
app.after(10, beat)
app._delete_key()
pump(1.0)
check('deleting on the PC: the window keeps working while it runs', stalls and max(stalls) < 0.5,
      f'longest pause {max(stalls) * 1000:.0f} ms' if stalls else '')
check('... and the files are gone and the list refreshed afterwards',
      wait(lambda: not (pc / 'Stuff').exists() and len(app.local.tree.get_children()) == 1, 10),
      app.local.tree.get_children())
mt.recycle = real_recycle

# --- connect, open /Mods, Ctrl+A, Delete
app.v_proto.set('FTP')
app.v_host.set('127.0.0.1')
app.v_port.set(str(port))
app.v_user.set('u')
app.v_pass.set('p')
app.connect()
check('connected', wait(lambda: app.connected, 20))
app.remote_go('/Mods')
check('server folder open', wait(lambda: app.remote_path == '/Mods' and 'OldMod' in app.remote_entries, 10))
app.active_pane = 'remote'
ctrl_a(app.remote.tree)
sel = app.remote.tree.selection()
check('Ctrl+A on the server side selects everything except ".."', len(sel) == 4 and '..' not in sel, sel)
seen = []
real_progress = app.transfers.delete_progress
app.transfers.delete_progress = lambda *a: (seen.append(a), real_progress(*a))
stalls.clear()
last[0] = time.perf_counter()
app._delete_key()
done = wait(lambda: not app.transfers.active and not (root / 'Mods' / 'OldMod').exists(), 60)
pump(1.0)
check('deleting on the server: a job that finishes, everything gone',
      done and not any((root / 'Mods').iterdir()), [p.name for p in (root / 'Mods').iterdir()])
check('... with progress shown', seen and seen[-1][0] == seen[-1][1] == 153, seen[-1:] if seen else 'none')
check('... and the server list refreshed (empty folder)',
      wait(lambda: not [i for i in app.remote.tree.get_children() if i != '..'], 10))
check('... and the window never paused for long', max(stalls) < 0.5, f'{max(stalls) * 1000:.0f} ms')

app.destroy()
srv.close_all()
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
