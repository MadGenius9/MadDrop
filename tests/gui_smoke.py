"""Headless window test (Linux + Xvfb) against the local test servers. Drives the real App:
connect, upload, deploy-with-backup, filter, split panes, pause, edit in place, tab-to-tab copy."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mod_core as core          # noqa: E402
import moddrop_gui as g          # noqa: E402

D = tempfile.mkdtemp(prefix='maddrop_gui_')
core.TRUST.path = os.path.join(D, 'known.json')
SFTP = core.ConnectionSettings('SFTP', '127.0.0.1', 2222, 'mdtest', 'mdpass123')
FTP = core.ConnectionSettings('FTP', '127.0.0.1', 2121, 'mdtest', 'mdpass123')
try:
    core.make_remote(SFTP).connect()
except core.TrustError as te:
    core.TRUST.accept(te.kind, te.host, te.port, te.fingerprint, te.key_type)

app = g.App(Path(D) / 'mod_uploader_profiles.json')
app.choose = lambda *a, **k: next((b[1] for b in a[2] if b[2] in ('accent', 'danger')), True) if len(a) > 2 else True
app.ask_conflict = lambda c: ('overwrite', True)
opened = []
app.opener = lambda path: opened.append(path)
results = []


def check(name, ok, extra=''):
    results.append((name, bool(ok)))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


def pump(sec=0.2):
    end = time.time() + sec
    while time.time() < end:
        app.update()
        time.sleep(0.02)


def wait(cond, sec=30):
    end = time.time() + sec
    while time.time() < end:
        pump(0.05)
        if cond():
            return True
    return False


def idle(sess=None):
    s = sess or app.cur
    return not s.transfers.active and not s.job_queue


def remote():
    r = core.make_remote(SFTP)
    r.connect()
    return r


# connect
app.v_host.set('127.0.0.1'); app.v_port.set('2222'); app.v_user.set('mdtest'); app.v_pass.set('mdpass123')
app.connect()
check('connect (SFTP)', wait(lambda: app.connected, 20))
pump(0.5)

# local test data
src = os.path.join(D, 'pc')
os.makedirs(os.path.join(src, 'MadColony', 'Config'))
with open(os.path.join(src, 'MadColony', 'ModInfo.xml'), 'w') as fh:
    fh.write('<ModInfo version="2"/>')
with open(os.path.join(src, 'MadColony', 'Config', 'blocks.xml'), 'w') as fh:
    fh.write('<blocks new="1"/>')
app.local_go(src)
pump()

# deploy with backup into /home/mdtest/Mods (which already has an older MadColony)
app.remote_go('/home/mdtest/Mods')
check('browse into Mods', wait(lambda: app.remote_path == '/home/mdtest/Mods' and 'MadColony' in app.remote_entries))
app.deploy_mod(os.path.join(src, 'MadColony'))
check('deploy: transfer ran', wait(lambda: app.transfers.active, 15) and wait(idle, 30))
r = remote()
backs = r.listdir('/home/mdtest/MadDrop_Backups') if r.is_dir('/home/mdtest/MadDrop_Backups') else []
new = r.read_range('/home/mdtest/Mods/MadColony/Config/blocks.xml', 0, 100)
check('deploy: old mod moved to MadDrop_Backups', any(e.name.startswith('MadColony_') for e in backs),
      ', '.join(e.name for e in backs))
check('deploy: new files are on the server', new == b'<blocks new="1"/>', new)
r.close()

# filter
pane = app.remote
pane.filter_entry.insert(0, 'Mad*')
pane._filter_typed()
pump(0.4)
shown = [i for i in pane.tree.get_children() if i != '..']
check('filter Mad* shows only matching rows', shown and all(i.startswith('Mad') for i in shown), shown)
pane.clear_filter()
pump(0.4)

# splits: drag the left/right gap and the transfers gap, then check they are remembered
w = app.hsplit.winfo_width()
app.hsplit.sash_place(0, int(w * 0.35), 1)
app._save_splits()
check('left/right split remembered', abs(app.settings['split_x'] - 0.35) < 0.03, app.settings['split_x'])
h = app.vsplit.winfo_height()
app.vsplit.sash_place(0, 1, h - 200)
pump()
app._save_splits()
check('transfers height remembered', abs(int(app.settings['split_y']) - 200) < 15, app.settings['split_y'])
app.transfers.toggle()
pump(0.3)
collapsed = h - app.vsplit.sash_coord(0)[1]
app.transfers.toggle()
pump(0.3)
check('collapsing Transfers hands the space to the panes', collapsed < 80, collapsed)

# pause / resume on a throttled download of the 3 MB file
app.remote_go('/home/mdtest')
wait(lambda: app.remote_path == '/home/mdtest')
app.settings['down_limit_kb'] = 512
app.apply_limits()
dl_dir = os.path.join(D, 'dl')
os.makedirs(dl_dir)
app.start_download(app._remote_items(['serverconfig.bin']), dl_dir)
wait(lambda: app.transfers.active, 10)
pump(1.0)
app.transfers.toggle_pause()
pump(0.6)
part = os.path.join(dl_dir, 'serverconfig.bin.part')
a = os.path.getsize(part) if os.path.exists(part) else -1
pump(1.5)
b = os.path.getsize(part) if os.path.exists(part) else -1
check('pause holds the download', a == b and a > 0 and app.transfers.stats.cget('text').startswith('Paused'),
      f'{a} -> {b}')
app.transfers.toggle_pause()
app.settings['down_limit_kb'] = 0
app.apply_limits()
check('resume finishes it', wait(idle, 40) and os.path.getsize(os.path.join(dl_dir, 'serverconfig.bin')) == 3000000)

# edit in place: open, change the local copy, it goes back up
app.edit_remote_path('/home/mdtest/serverconfig.xml')
check('edit: file opened in the editor', wait(lambda: bool(opened), 15), opened[-1:] and os.path.basename(opened[-1]))
with open(opened[-1], 'w') as fh:
    fh.write('<ServerSettings edited="yes"/>')
r = remote()
ok = wait(lambda: r.read_range('/home/mdtest/serverconfig.xml', 0, 100) == b'<ServerSettings edited="yes"/>', 20)
check('edit: saving uploads it back', ok)
r.close()

# second tab (FTP) and server-to-server copy
t2 = app.new_session(show_card=False)
with app.using(t2):
    app.v_host.set('127.0.0.1'); app.v_proto.set('FTP'); app.v_port.set('2121')
    app.v_user.set('mdtest'); app.v_pass.set('mdpass123')
    app.connect()
check('second tab connects (FTP)', wait(lambda: t2.connected, 20))
first = app.sessions[0]
app.select_session(first)
pump(0.3)
app.copy_between_tabs(app._remote_items(['serverconfig.xml']), first, t2)
check('copy to another server tab', wait(lambda: first.transfers.active, 10) and wait(lambda: idle(first), 30))
fr = core.make_remote(FTP)
fr.connect()
names = [e.name for e in fr.listdir(t2.remote_path)]
check('file arrived on the other server', 'serverconfig.xml' in names, t2.remote_path)
fr.close()

# local rename + delete
p = os.path.join(src, 'MadColony', 'ModInfo.xml')
app.prompt = lambda *a, **k: 'ModInfo2.xml'
app.local_rename(p)
check('local rename', os.path.exists(os.path.join(src, 'MadColony', 'ModInfo2.xml')))
app.local_delete([os.path.join(src, 'MadColony', 'ModInfo2.xml')])
# deleting on the PC runs in the background (so a big folder can't freeze the window)
check('local delete', wait(lambda: not os.path.exists(os.path.join(src, 'MadColony', 'ModInfo2.xml')), 10))

# cleanup server
r = remote()
for pth in ('/home/mdtest/MadDrop_Backups',):
    if r.is_dir(pth):
        core.delete_tree(r, pth)
r.close()
for t in app.sessions:
    if t.edit:
        t.edit.stop_all()
app.destroy()
shutil.rmtree(D, ignore_errors=True)
bad = [n for n, ok in results if not ok]
print(f'\n{len(results) - len(bad)}/{len(results)} passed')
sys.exit(1 if bad else 0)
