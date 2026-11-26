"""Edit in place with the "Open with" pop-up, in the real window (Linux + Xvfb, own FTP server).

    xvfb-run python tests/gui_edit.py

Double-clicking a server file asks which program to use; picking one opens the file in it and
every save goes back to the server. "Always use this for .xml files" stops the question for that
type; right-click > Open with… still asks; Settings can forget the choices; a program that will
not start gives a plain error and is not remembered."""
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


D = Path(tempfile.mkdtemp(prefix='maddrop_edit_'))
root = D / 'ftproot'
(root / 'Config').mkdir(parents=True)
(root / 'Config' / 'serverconfig.xml').write_text('<property name="MaxPlayers" value="8"/>')
(root / 'Config' / 'notes.txt').write_text('hello')
auth = DummyAuthorizer()
auth.add_user('u', 'p', str(root), perm='elradfmwMT')
srv = ThreadedFTPServer(('127.0.0.1', 0), type('H', (FTPHandler,), {'authorizer': auth,
                                                                      'passive_ports': range(39300, 39600)}))
threading.Thread(target=srv.serve_forever, daemon=True).start()

FAKE_NPP = sys.executable           # an existing file, standing in for notepad++.exe
mt.installed_programs = lambda: [('Notepad++', FAKE_NPP), ('Notepad', 'notepad.exe'),
                                 ('Windows default program', 'windows')]
launched = []
broken = set()


def fake_launch(cmd, path):
    if cmd in broken:
        raise OSError(f'Could not start {cmd}. Is it still installed? Pick another program.')
    launched.append((cmd, path))


mt.launch = fake_launch

app = g.App(D / 'p.json')


def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.update()
        time.sleep(0.01)


def wait(cond, sec):
    end = time.time() + sec
    while time.time() < end:
        pump(0.05)
        if cond():
            return True
    return False


asked = []


def answer(label, remember=False, delay=400):
    """When the pop-up shows: note what it offers, tick "Always use this" if asked, click label."""
    def go():
        d = getattr(app, '_open_with_dlg', None)
        if d is None or not d.winfo_exists():
            app.after(100, go)
            return
        asked.append([lbl for lbl, _ in d.buttons])
        if remember:
            d.v_remember.set(True)
        dict(d.buttons)[label].invoke()
    app.after(delay, go)


def no_popup_expected():
    app._open_with_dlg = None


pump(0.3)
check('the default is "Ask every time"', app.settings['editor'] == 'ask')
app.v_proto.set('FTP')
app.v_host.set('127.0.0.1')
app.v_port.set(str(srv.socket.getsockname()[1]))
app.v_user.set('u')
app.v_pass.set('p')
app.connect()
check('connected', wait(lambda: app.connected, 20))
app.remote_go('/Config')
wait(lambda: 'serverconfig.xml' in app.remote_entries, 10)

# 1. double-click asks, offers the programs, opens with the one picked
answer('Notepad++')
app.remote_open('serverconfig.xml')
check('double-click asks which program, listing the editors found',
      asked and asked[-1] == ['Notepad++', 'Notepad', 'Windows default program', 'Other program…'], asked[-1:])
check('... and opens the file with the one picked',
      wait(lambda: launched and launched[-1][0] == FAKE_NPP and launched[-1][1].endswith('serverconfig.xml'), 10),
      launched[-1:])
local = launched[-1][1]
time.sleep(1.1)
Path(local).write_text('<property name="MaxPlayers" value="16"/>')
check('saving in the editor uploads it back to the server',
      wait(lambda: 'value="16"' in (root / 'Config' / 'serverconfig.xml').read_text(), 15))

# 2. not remembered: asks again
n = len(asked)
answer('Notepad', remember=True)
app.remote_open('serverconfig.xml')
check('without "Always use this" it asks again next time', wait(lambda: len(asked) == n + 1, 10))
check('... and opens with that program', wait(lambda: launched[-1][0] == 'notepad.exe', 10))

# 3. remembered for .xml: no pop-up for .xml, still asks for .txt
n, m = len(asked), len(launched)
app.remote_open('serverconfig.xml')
check('"Always use this for .xml files": no pop-up for .xml any more',
      wait(lambda: len(launched) == m + 1, 10) and len(asked) == n and launched[-1][0] == 'notepad.exe')
answer('Windows default program')
app.remote_open('notes.txt')
check('... but other file types still ask', wait(lambda: len(asked) == n + 1, 10) and
      wait(lambda: launched[-1][0] == 'windows', 10))

# 4. Open with… always asks, even for .xml
n = len(asked)
answer('Notepad++')
app.edit_selected('serverconfig.xml', force_ask=True)
check('right-click > Open with… always asks', wait(lambda: len(asked) == n + 1, 10))

# 5. Settings: forget the remembered choices
dlg = g.SettingsDialog(app)
pump(0.3)
shown = dlg.forget_btn.winfo_ismapped() and '.xml' in dlg.forget_btn.cget('text')
dlg.forget_btn.invoke()
pump(0.2)
check('Settings shows the remembered choice and can forget it', shown and not app.settings['editor_by_ext'],
      app.settings.get('editor_by_ext'))
dlg.destroy()
pump(0.2)

# 6. a program that will not start: plain error, not remembered, asks next time
broken.add(FAKE_NPP)
answer('Notepad++', remember=True)
toasts = []
real_toast = app.toast
app.toast = lambda title, msg='', kind='success': (toasts.append((title, msg, kind)), real_toast(title, msg, kind))
app.remote_open('serverconfig.xml')
check('a program that will not start gives a plain error',
      wait(lambda: any(k == 'error' and 'Pick another program' in m for _, m, k in toasts), 10), toasts[-2:])
pump(0.5)
check('... and is not remembered (it asks again next time)', '.xml' not in app.settings.get('editor_by_ext', {}),
      app.settings.get('editor_by_ext'))
check('... and no "Opened in your editor" message came first',
      not any(t.startswith('Editing serverconfig') for t, _, _ in toasts), [t for t, _, _ in toasts])

app.destroy()
srv.close_all()
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
