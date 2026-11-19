"""Headless test (Xvfb) of compare, bookmarks, live log viewer and scheduled backups."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mod_core as core          # noqa: E402
import mad_backup                # noqa: E402
import moddrop_gui as g          # noqa: E402

D = tempfile.mkdtemp(prefix='maddrop_x_')
core.TRUST.path = os.path.join(D, 'known.json')
SFTP = core.ConnectionSettings('SFTP', '127.0.0.1', 2222, 'mdtest', 'mdpass123')
try:
    core.make_remote(SFTP).connect()
except core.TrustError as te:
    core.TRUST.accept(te.kind, te.host, te.port, te.fingerprint, te.key_type)
app = g.App(Path(D) / 'mod_uploader_profiles.json')
app.choose = lambda *a, **k: True
results = []


def check(name, ok, extra=''):
    results.append((name, bool(ok)))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


def wait(cond, sec=30):
    end = time.time() + sec
    while time.time() < end:
        app.update()
        time.sleep(0.03)
        if cond():
            return True
    return False


r = core.make_remote(SFTP)
r.connect()
base = '/home/mdtest/cmp'
if r.is_dir(base):
    core.delete_tree(r, base)
r.makedirs(base)
pc = os.path.join(D, 'pc')
os.makedirs(pc)
for name, data in (('same.txt', b'abc'), ('changed.txt', b'local version'), ('pc_only.txt', b'x')):
    with open(os.path.join(pc, name), 'wb') as fh:
        fh.write(data)
for name, data in (('same.txt', b'abc'), ('changed.txt', b'server'), ('server_only.txt', b'y')):
    p = os.path.join(D, name + '.up')
    with open(p, 'wb') as fh:
        fh.write(data)
    r.upload(p, core.rjoin(base, name), lambda n: None)
r.set_mtime(core.rjoin(base, 'same.txt'), int(os.path.getmtime(os.path.join(pc, 'same.txt'))))
log_path = '/home/mdtest/cmp/server.log'
p = os.path.join(D, 'log.up')
with open(p, 'w') as fh:
    fh.write('2026-11-16 INF Server starting\n2026-11-16 WRN Low memory\n')
r.upload(p, log_path, lambda n: None)

app.v_host.set('127.0.0.1'); app.v_port.set('2222'); app.v_user.set('mdtest'); app.v_pass.set('mdpass123')
app.v_save_profile.set(True); app.v_profile_name.set('Test server')
app.connect()
check('connect', wait(lambda: app.connected, 20))
app.local_go(pc)
app.remote_go(base)
wait(lambda: app.remote_path == base and 'server_only.txt' in app.remote_entries)

# compare
app.toggle_compare()
wait(lambda: False, 0.3)


def tags(tree, iid):
    return [t for t in tree.item(iid, 'tags') if str(t).startswith('cmp_')]


L, R = app.local.tree, app.remote.tree
ok = (tags(L, os.path.join(pc, 'pc_only.txt')) == ['cmp_only'] and tags(R, 'server_only.txt') == ['cmp_only']
      and tags(L, os.path.join(pc, 'changed.txt')) == ['cmp_diff'] and tags(R, 'changed.txt') == ['cmp_diff']
      and tags(L, os.path.join(pc, 'same.txt')) == [] and tags(R, 'same.txt') == [])
check('compare marks only-here / different / same', ok, app.cmp_lbl.cget('text').replace('\n', ', '))
app.remote.filter_entry.insert(0, 'changed')
app.remote._filter_typed()
wait(lambda: False, 0.4)
check('compare colours survive the filter', tags(R, 'changed.txt') == ['cmp_diff'])
app.remote.clear_filter()
app.toggle_compare()
wait(lambda: False, 0.3)
check('compare off clears the colours', tags(R, 'server_only.txt') == [])

# bookmarks
app.bookmark_here()
check('bookmark saved for this server', base in app._bookmarks())
app.remote_go('/home/mdtest')
wait(lambda: app.remote_path == '/home/mdtest')
app.remote_go(app._bookmarks()[0])
check('bookmark jumps back', wait(lambda: app.remote_path == base))

# live log
lv = app.follow_log(log_path)
check('log viewer shows the end of the file', wait(lambda: any('Low memory' in x for x in lv.lines), 15))
with open(p, 'a') as fh:
    fh.write('2026-11-16 ERR Exception in ModInfo\n')
r.upload(p, log_path, lambda n: None)
check('new lines arrive live', wait(lambda: any('ERR Exception' in x for x in lv.lines), 15))
lv.v_only.set('Errors')
lv.render()
shown = lv.text._textbox.get('1.0', 'end').strip().splitlines()
check('errors-only view', shown == ['2026-11-16 ERR Exception in ModInfo'], shown)
lv.close()

# scheduled backup
# the scheduled run logs in with an SSH key, so no password prompt is involved
prof = app.store.get('Test server')
prof['key_file'] = os.environ.get('MADDROP_TEST_KEY', '/home/claude/testsrv/userkey')
app.store.put_site('Test server', prof)
job = mad_backup.new_job('cmp', 'Test server', base, os.path.join(D, 'backups'))
job['keep'] = 2
app._backup_jobs().append(job)
check('new daily job waits for its time', not mad_backup.is_due(dict(job, at='23:59')) or time.strftime('%H:%M') >= '23:58')
for i in range(3):
    app.run_backup_job(job, manual=True)
    wait(lambda: job['id'] not in app._backups_running, 30)
    time.sleep(1.1 if i < 2 else 0)
snaps = mad_backup.snapshots(job)
check('backup run makes a dated copy', snaps and os.path.exists(os.path.join(snaps[-1], 'cmp', 'changed.txt')),
      job['last_result'])
check('only the newest 2 copies are kept', len(snaps) == 2, [s.name for s in snaps])
job['mode'] = 'hours'
job['hours'] = 6
check('every-6-hours job not due right after a run', not mad_backup.is_due(job))
job['last_run'] -= 7 * 3600
check('…and due 7 hours later', mad_backup.is_due(job))
app._save_settings()

# headless run (what Windows Task Scheduler calls)
os.environ['MADDROP_HOME'] = D
core_data_dir = core.data_dir
core.data_dir = lambda: Path(D)     # where the headless run finds the settings and writes its log
rc = mad_backup.cli('cmp')
core.data_dir = core_data_dir
check('MadDrop --backup "cmp" works without the window', rc == 0,
      open(os.path.join(D, 'maddrop_backup.log')).read().strip().splitlines()[-1])

core.delete_tree(r, base)
r.close()
app.destroy()
shutil.rmtree(D, ignore_errors=True)
bad = [n for n, ok in results if not ok]
print(f'\n{len(results) - len(bad)}/{len(results)} passed')
sys.exit(1 if bad else 0)
