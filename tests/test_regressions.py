"""Regression tests that need no outside servers (a local pyftpdlib FTP server is started here).

    python tests/test_regressions.py

Covers: resume never appends to / keeps an older server file, resume still continues a real
partial upload, resumed downloads don't keep an older local copy, downloads keep the server's
date, sync compare catches same-size edits, a failed listing is not taken as an empty folder,
and one failed date-set doesn't switch dates off for the rest of the job."""
import datetime
import errno
import ftplib
import json
import os
import select
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pyftpdlib.authorizers import DummyAuthorizer   # noqa: E402
from pyftpdlib.handlers import FTPHandler           # noqa: E402
from pyftpdlib.servers import ThreadedFTPServer     # noqa: E402

import mod_core as core                             # noqa: E402
import mod_sync as sy                               # noqa: E402
import mad_backup as mb                             # noqa: E402
import mod_sites                                    # noqa: E402
from pathlib import Path                            # noqa: E402

results = []


def check(name, ok, extra=''):
    results.append(bool(ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


D = tempfile.mkdtemp(prefix='maddrop_reg_')
ROOT = os.path.join(D, 'ftproot')
os.makedirs(ROOT)
auth = DummyAuthorizer()
auth.add_user('u', 'p', ROOT, perm='elradfmwMT')
handler = type('H', (FTPHandler,), {})
handler.authorizer = auth
handler.passive_ports = range(32000, 32900)
srv = ThreadedFTPServer(('127.0.0.1', 0), handler)
PORT = srv.socket.getsockname()[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
S = core.ConnectionSettings('FTP', '127.0.0.1', PORT, 'u', 'p')


class Logs(core.Reporter):
    def __init__(self):
        self.lines = []

    def log(self, m):
        self.lines.append(m)


def srv_path(*p):
    return os.path.join(ROOT, *p)


def put(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as fh:
        fh.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def read(path):
    with open(path, 'rb') as fh:
        return fh.read()


def uploader(rep=None, **k):
    return core.Uploader(lambda: core.make_remote(S), rep or Logs(), retry_delay=0.1, workers=2, **k)


# ------------------------------------------------------------- 1. resume vs an older server file
pc = os.path.join(D, 'pc1', 'Mod')
put(os.path.join(pc, 'a.xml'), b'NEW-VERSION-A, longer than the old one\n', 1_700_000_000)
put(os.path.join(pc, 'b.xml'), b'NEW-B\n', 1_700_000_000)
put(srv_path('Mod', 'a.xml'), b'OLD-VERSION-A\n', 1_600_000_000)    # shorter: was appended to
put(srv_path('Mod', 'b.xml'), b'OLD-B\n', 1_600_000_000)            # same size: was kept
up = uploader()
up.resume = True            # what a resumed job (mod_tools.run_job) does
res = up.run([pc], '/')
check('resume: older shorter file is replaced, not appended to',
      read(srv_path('Mod', 'a.xml')) == read(os.path.join(pc, 'a.xml')), read(srv_path('Mod', 'a.xml')))
check('resume: older same-size file is replaced, not called complete',
      read(srv_path('Mod', 'b.xml')) == b'NEW-B\n', read(srv_path('Mod', 'b.xml')))

# ------------------------------------------------------------- 2. resume still continues a real partial
big = os.urandom(600_000)
pc2 = os.path.join(D, 'pc2', 'Big')
put(os.path.join(pc2, 'big.bin'), big)
put(srv_path('Big', 'big.bin'), big[:250_000])
rep = Logs()
up = uploader(rep)
up.resume = True
res = up.run([pc2], '/')
check('resume: genuine half-sent file is continued and ends identical',
      read(srv_path('Big', 'big.bin')) == big and any('continuing' in l for l in rep.lines),
      next((l for l in rep.lines if 'Resume' in l), 'no resume line'))
# same size but different content at the end of the partial -> full re-send
put(srv_path('Big', 'big.bin'), big[:200_000] + b'X' * 50_000)
rep = Logs()
up = uploader(rep)
up.resume = True
up.run([pc2], '/')
check('resume: a partial that is not this file is sent again in full',
      read(srv_path('Big', 'big.bin')) == big and any('different file' in l for l in rep.lines))

# ------------------------------------------------------------- 3. downloads: dates and resume
put(srv_path('Dl', 'c.xml'), b'SERVER-C\n', 1_650_000_000)
dl = os.path.join(D, 'dl')
r = core.make_remote(S)
r.connect()
ent = {e.name: e for e in r.listdir('/Dl')}['c.xml']
r.close()
check('MLSD listing has exact dates', ent.mtime == 1_650_000_000, ent.mtime)
put(os.path.join(dl, 'Dl', 'c.xml'), b'LOCAL-C\n\n', 1_500_000_000)     # same size (9), older
d = core.Downloader(lambda: core.make_remote(S), Logs(), retry_delay=0.1, workers=2)
d.resume = True
d.run([('/Dl', True, 0, None)], dl)
got = os.path.join(dl, 'Dl', 'c.xml')
check('resumed download replaces an older same-size local copy', read(got) == b'SERVER-C\n', read(got))
check('downloaded file gets the server date', int(os.path.getmtime(got)) == 1_650_000_000,
      int(os.path.getmtime(got)))
d = core.Downloader(lambda: core.make_remote(S), Logs(), retry_delay=0.1, workers=2)
d.resume = True
res = d.run([('/Dl', True, 0, None)], dl)
check('resumed download skips a file that is really there', res.skipped == ['Dl/c.xml'], res.skipped)


# ------------------------------------------------------------- 4. sync compare
class FakeRemote:
    def __init__(self, exact, mdtm=None):
        self.listing_mtime_exact = exact
        self.preserves_mtime = True
        if mdtm is not None:
            self.precise_mtime = lambda p: mdtm


T = 1_700_000_000
local = {'cfg.xml': sy.Entry(False, 100, T)}
remote_map = {'cfg.xml': sy.Entry(False, 100, T - 3600)}
items = sy.compare(local, remote_map, 'up', FakeRemote(True), '/')
check('sync: same-size edit is found on servers with exact listing dates (SFTP / MLSD)',
      len(items) == 1 and items[0].action == 'upload' and items[0].checked, items)
items = sy.compare(local, {'cfg.xml': sy.Entry(False, 100, None)}, 'up', FakeRemote(False, T - 3600), '/')
check('sync: same-size edit is found via MDTM on LIST-only servers',
      len(items) == 1 and items[0].checked, items)
items = sy.compare(local, {'cfg.xml': sy.Entry(False, 100, None)}, 'up', FakeRemote(False, T), '/')
check('sync: an unchanged file stays out of the list', items == [], items)
many_l = {f'f{i}.xml': sy.Entry(False, 10, T) for i in range(sy.MAX_MDTM_CHECKS + 50)}
many_r = {k: sy.Entry(False, 10, None) for k in many_l}
calls = []
fr = FakeRemote(False)
fr.precise_mtime = lambda p: calls.append(p) or T
items = sy.compare(many_l, many_r, 'up', fr, '/')
check('sync: past the MDTM budget a same-size file is an unticked conflict, not "same"',
      len(items) == 50 and all(i.kind == 'conflict' and not i.checked for i in items), len(items))
calls.clear()
diff_l = {f'g{i}.xml': sy.Entry(False, 11, T) for i in range(20)}
sy.compare(diff_l, {k: sy.Entry(False, 10, None) for k in diff_l}, 'up', fr, '/')
check('sync: files whose size already differs spend no MDTM calls', calls == [], len(calls))
calls.clear()
sy.compare(many_l, {k: sy.Entry(False, 10, T) for k in many_l}, 'up', FakeRemote(True), '/')
check('sync: no MDTM calls when the listing has exact dates', calls == [])


# ------------------------------------------------------------- 5. listing errors are not "empty"
class FlakyRemote:
    def __init__(self, exc):
        self.exc, self.calls = exc, 0

    def listdir(self, path):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return [core.RemoteEntry('x.xml', False, 1, None)]


class C:
    def __init__(self, remote):
        self.remote = remote


up = uploader()
fl = FlakyRemote(ConnectionResetError('reset'))
try:
    up._listing(C(fl), '/a')
    check('listing: a dropped connection is raised (so it is retried)', False)
except ConnectionResetError:
    check('listing: a dropped connection is raised (so it is retried)', '/a' not in up._listing_cache)
fl.exc = None
check('listing: the retry then lists the folder', 'x.xml' in up._listing(C(fl), '/a'))
check('listing: a missing folder is empty',
      up._listing(C(FlakyRemote(FileNotFoundError(errno.ENOENT, 'no'))), '/b') == {})
check('listing: a refused LIST (5xx) is empty', up._listing(C(FlakyRemote(ftplib.error_perm('550 no'))), '/c') == {})


# ------------------------------------------------------------- 6. one failed MFMT
class MfmtOnce(core.FtpRemote):
    """The date of one file can't be set (a one-off "451 busy" reply to the pipelined MFMT, or a
    dropped link on the classic path); the next files must still get theirs."""
    failed = []

    def set_mtime(self, path, mtime):
        if not MfmtOnce.failed:
            MfmtOnce.failed.append(path)
            raise ConnectionResetError('link dropped')
        super().set_mtime(path, mtime)

    def set_mtime_later(self, path, mtime, on_error):
        if not MfmtOnce.failed:
            MfmtOnce.failed.append(path)
            on_error(ftplib.error_temp('451 File busy.'))
            return True
        return super().set_mtime_later(path, mtime, on_error)


pc6 = os.path.join(D, 'pc6', 'Dates')
for i in range(4):
    put(os.path.join(pc6, f'd{i}.xml'), b'x' * i, 1_600_000_000 + i)
up = core.Uploader(lambda: MfmtOnce(S), Logs(), retry_delay=0.1, workers=1)
up.run([pc6], '/')
dated = [i for i in range(4) if int(os.path.getmtime(srv_path('Dates', f'd{i}.xml'))) == 1_600_000_000 + i]
check('one failed date-set does not switch dates off for the rest', len(dated) == 3, dated)

# ------------------------------------------------------------- 7. FTP round trips
cmds = []
_orig_putline = core._FtpLog.putline


def _count_putline(self, line):
    cmds.append(line.split(' ', 1)[0].upper())
    return _orig_putline(self, line)


core._FtpLog.putline = _count_putline
pc7 = os.path.join(D, 'pc7', 'Trips')
for i in range(12):
    put(os.path.join(pc7, f'sub{i % 3}', f't{i}.xml'), b'<t/>' * (i + 1), 1_600_000_000 + i)
core.Uploader(lambda: core.make_remote(S), Logs(), workers=2).run([pc7], '/')
cmds.clear()
core.Uploader(lambda: core.make_remote(S), Logs(), workers=2, conflict_mode='ask',
              on_conflict=lambda c: ('overwrite', True)).run([pc7], '/')
check('listings stay in binary mode (no TYPE A / TYPE I flip per folder)', cmds.count('TYPE') <= 2,
      cmds.count('TYPE'))
check('existing folders are found in the listing, not re-made (ask mode)', 'MKD' not in cmds, cmds.count('MKD'))
cmds.clear()
core.Uploader(lambda: core.make_remote(S), Logs(), workers=2).run([pc7], '/')
check('overwrite mode: one MKD per existing folder', cmds.count('MKD') == 4, cmds.count('MKD'))
r = core.make_remote(S)
r.connect()
cmds.clear()
n = core.delete_tree(r, '/Trips')
r.close()
check('delete: one DELE per file, no SIZE/MDTM/CWD probing',
      n == 16 and cmds.count('DELE') == 12 and 'SIZE' not in cmds and 'MDTM' not in cmds, (n, cmds.count('CWD')))


class Vsftpd(core.FtpRemote):
    """Answers MKD of an existing folder with a bare 550, like vsftpd."""
    def connect(self):
        super().connect()
        real = self.ftp.voidcmd

        def voidcmd(cmd):
            if cmd.upper().startswith('MKD '):
                try:
                    return real(cmd)
                except ftplib.error_perm:
                    raise ftplib.error_perm('550 Create directory operation failed.')
            return real(cmd)
        self.ftp.voidcmd = voidcmd


os.makedirs(srv_path('Vs', 'old'), exist_ok=True)
v = Vsftpd(S)
v.connect()
cmds.clear()
made = v.mkdir('/Vs/old')
check('vsftpd-style bare 550 on an existing folder: MKD + one CWD', made is False and cmds == ['MKD', 'CWD'], cmds)
v.close()
core._FtpLog.putline = _orig_putline


# ------------------------------------------------------------- 8. a session that loses its login
class LosesLogin(core.FtpRemote):
    hit = []

    def upload(self, *a, **k):
        if not LosesLogin.hit:
            LosesLogin.hit.append(1)
            raise ftplib.error_perm('530 Log in with USER and PASS first.')
        return super().upload(*a, **k)


pc8 = os.path.join(D, 'pc8', 'Relogin')
for i in range(3):
    put(os.path.join(pc8, f'r{i}.xml'), b'r' * (i + 1))
res = core.Uploader(lambda: LosesLogin(S), Logs(), retry_delay=0.1, workers=1).run([pc8], '/')
check('530 on a logged-in connection reconnects and carries on (not fatal)',
      LosesLogin.hit and not res.failed and len(res.uploaded) == 3, res.summary())
bad = core.ConnectionSettings('FTP', '127.0.0.1', S.port, 'u', 'wrong-password')
try:
    core.Uploader(lambda: core.make_remote(bad), Logs(), retry_delay=0.1, workers=1).run([pc8], '/')
    check('a wrong password still stops at once', False)
except ftplib.error_perm as e:
    check('a wrong password still stops at once', str(e).startswith('530'), str(e))

# ------------------------------------------------------------- 9. names that are not UTF-8
import socket          # noqa: E402
import socketserver    # noqa: E402

RAW = {b'/Mods/ok.xml': b'ok', b'/Mods/Caf\xe9.xml': b'latin-1 name', '/Mods/Привет.xml'.encode(): b'utf-8 name'}
SEEN = []


class RawFtp(socketserver.StreamRequestHandler):
    """A tiny FTP server that sends names as the raw bytes on its disk (like vsftpd)."""
    def reply(self, line):
        self.wfile.write(line + b'\r\n')

    def data(self):
        conn, _ = self.pasv.accept()
        self.pasv.close()
        return conn

    def handle(self):
        mlsd = self.server.mlsd
        self.reply(b'220 raw')
        for line in self.rfile:
            cmd, _, arg = line.rstrip(b'\r\n').partition(b' ')
            cmd = cmd.upper()
            SEEN.append(line)
            if cmd == b'USER':
                self.reply(b'331 pass')
            elif cmd == b'PASS':
                self.reply(b'230 in')
            elif cmd == b'FEAT':
                self.reply(b'211-x\r\n MDTM\r\n SIZE\r\n' + (b' MLST type*;size*;modify*;\r\n' if mlsd else b'') + b'211 end')
            elif cmd in (b'OPTS', b'TYPE'):
                self.reply(b'200 ok')
            elif cmd == b'PWD':
                self.reply(b'257 "/"')
            elif cmd == b'CWD':
                self.reply(b'250 ok' if arg in (b'/', b'/Mods') else b'550 no')
            elif cmd == b'PASV':
                self.pasv = socket.socket()
                self.pasv.bind(('127.0.0.1', 0))
                self.pasv.listen(1)
                port = self.pasv.getsockname()[1]
                self.reply(b'227 ok (127,0,0,1,%d,%d)' % (port >> 8, port & 255))
            elif cmd in (b'MLSD', b'LIST'):
                self.reply(b'150 here')
                conn = self.data()
                for path, body in RAW.items():
                    name = path.rsplit(b'/', 1)[1]
                    if cmd == b'MLSD':
                        conn.sendall(b'type=file;size=%d;modify=20260101000000; %s\r\n' % (len(body), name))
                    else:
                        conn.sendall(b'-rw-r--r--   1 u g %8d Jan  1  2026 %s\r\n' % (len(body), name))
                conn.close()
                self.reply(b'226 done')
            elif cmd == b'RETR':
                if arg not in RAW:
                    self.pasv.close()
                    self.reply(b'550 no such file')
                    continue
                self.reply(b'150 here')
                conn = self.data()
                conn.sendall(RAW[arg])
                conn.close()
                self.reply(b'226 done')
            elif cmd == b'QUIT':
                self.reply(b'221 bye')
                return
            else:
                self.reply(b'502 no')


for mlsd in (True, False):
    raw = socketserver.ThreadingTCPServer(('127.0.0.1', 0), RawFtp)
    raw.daemon_threads = True
    raw.mlsd = mlsd
    threading.Thread(target=raw.serve_forever, daemon=True).start()
    RS = core.ConnectionSettings('FTP', '127.0.0.1', raw.server_address[1], 'u', 'p')
    kind = 'MLSD' if mlsd else 'LIST'
    r = core.make_remote(RS)
    r.connect()
    try:
        names = sorted(e.name for e in r.listdir('/Mods'))
        check(f'{kind}: a listing with a non-UTF-8 name works and keeps the UTF-8 ones', len(names) == 3 and
              'Привет.xml' in names, names)
        latin = next(n for n in names if n.startswith('Caf'))
        check(f'{kind}: that file can still be fetched (its exact bytes go back to the server)',
              r.read_range('/Mods/' + latin, 0, 100) == b'latin-1 name')
        check(f'{kind}: the connection is fine afterwards', r.read_range('/Mods/ok.xml', 0, 10) == b'ok')
    except Exception as e:
        check(f'{kind}: non-UTF-8 names', False, repr(e))
    r.close()
    dl8 = os.path.join(D, 'dl8_' + kind)
    res = core.Downloader(lambda: core.make_remote(RS), Logs(), retry_delay=0.1, workers=1).run(
        [('/Mods', True, 0, None)], dl8)
    got = sorted(os.listdir(os.path.join(dl8, 'Mods')))
    check(f'{kind}: download saves it with a readable name (Caf\xe9.xml)',
          not res.failed and 'Caf\xe9.xml' in got and read(os.path.join(dl8, 'Mods', 'Caf\xe9.xml')) == b'latin-1 name',
          (got, res.failed))
    raw.shutdown()
    raw.server_close()

# ------------------------------------------------------------- 10. a refused extra connection
class SlowRefused(core.FtpRemote):
    def connect(self):
        time.sleep(0.5)
        raise socket.timeout('timed out')


made = []


def factory():
    made.append(1)
    return core.make_remote(S) if len(made) == 1 else SlowRefused(S)


pc10 = os.path.join(D, 'pc10', 'Race')
for i in range(2):
    put(os.path.join(pc10, f'race{i}.xml'), b'r' * (i + 1))
rep10 = Logs()
# single files (no folder task first in the queue): connection 2 takes one, fails after 0.5 s and
# puts it back - by then connection 1 has finished the other one
res = core.Uploader(factory, rep10, retry_delay=0.1, retries=0, workers=2).run(
    [os.path.join(pc10, 'race0.xml'), os.path.join(pc10, 'race1.xml')], '/Race')
check('a file put back by a connection that could not open is still uploaded',
      sorted(res.uploaded) == ['race0.xml', 'race1.xml'] and not res.failed, (res.uploaded, res.failed))


# safety net: a task nobody can take is reported, never silently dropped
eng = core.Uploader(lambda: core.make_remote(S), Logs(), workers=1)
eng._reset()
eng._made = set()
eng._plan = core.Plan()
eng.remote_base = '/'
r10 = core.Result()
eng.res = r10
eng.q.append(core.FileTask(os.path.join(pc10, 'race0.xml'), '/Race/race0.xml', 1, 0, 'Race/race0.xml'))
eng.stop = True          # workers stop at once, the task stays queued
eng.scan_finished = True
eng._execute(None, r10)
check('a task left in the queue at the end is reported as failed, not dropped',
      [f[0] for f in r10.failed] == ['Race/race0.xml'], r10.failed)

# ------------------------------------------------------------- 11. scheduled backups
bdir = os.path.join(D, 'backups')
job = mb.new_job('srv', 'site', '/Live', bdir)
job['keep'] = 2
put(srv_path('Live', 'cfg.xml'), b'cfg')
put(srv_path('Live', 'logs', 'rotated.log'), b'old log')
os.makedirs(bdir, exist_ok=True)
for stamp in ('2026-01-01_0300', '2026-01-02_0300'):
    put(os.path.join(bdir, f'srv_{stamp}', 'cfg.xml'), b'good')
# a run that died half-way (PC asleep) - an hour ago, and one from two days ago
os.makedirs(os.path.join(bdir, 'srv_2026-01-03_0300.partial'))
os.makedirs(os.path.join(bdir, 'srv_2025-12-30_0300.partial'))
os.utime(os.path.join(bdir, 'srv_2025-12-30_0300.partial'), (time.time() - 3 * 86400,) * 2)
check('backups: a .partial folder is not counted as a snapshot',
      [p.name for p in mb.snapshots(job)] == ['srv_2026-01-01_0300', 'srv_2026-01-02_0300'])


class Rotating(core.FtpRemote):
    """The server rotates its log while the backup runs: listed, then gone before RETR."""
    def download(self, remote, local, *a, **k):
        if remote.endswith('rotated.log') and os.path.exists(srv_path('Live', 'logs', 'rotated.log')):
            os.remove(srv_path('Live', 'logs', 'rotated.log'))
        return super().download(remote, local, *a, **k)


real_make = core.make_remote
core.make_remote = lambda s: Rotating(s) if s.protocol == 'FTP' else real_make(s)
try:
    ok, msg = mb.run_backup(job, S, Logs(), workers=2)
finally:
    core.make_remote = real_make
names = sorted(os.listdir(bdir))
check('backups: a file deleted on the server mid-backup does not throw the backup away',
      ok and 'deleted on the server' in msg, msg)
newest = [n for n in names if not n.endswith('.partial')][-1]
check('backups: the finished snapshot has its real name and the files',
      read(os.path.join(bdir, newest, 'Live', 'cfg.xml')) == b'cfg', names)
check('backups: keep=2 counts only finished snapshots', len([n for n in names if not n.endswith('.partial')]) == 2,
      names)
check('backups: a stale .partial (2 days) is cleaned up, a recent one (maybe still running) is not',
      'srv_2025-12-30_0300.partial' not in names and 'srv_2026-01-03_0300.partial' in names, names)


class Denied(core.FtpRemote):
    def download(self, remote, local, *a, **k):
        if remote.endswith('cfg.xml'):
            raise ftplib.error_perm('550 Permission denied.')
        return super().download(remote, local, *a, **k)


before = sorted(os.listdir(bdir))
core.make_remote = lambda s: Denied(s) if s.protocol == 'FTP' else real_make(s)
try:
    ok, msg = mb.run_backup(job, S, Logs(), workers=2)
finally:
    core.make_remote = real_make
check('backups: a real failure still discards the incomplete copy, leaving nothing behind',
      not ok and sorted(os.listdir(bdir)) == before, (msg, sorted(os.listdir(bdir))))

spath = Path(D) / 'settings.json'
st = mod_sites.SiteStore(spath)
st.data.setdefault('settings', {})['backups'] = [dict(job)]
st.save()
other = mod_sites.SiteStore(spath)            # the window, while the backup runs
other.data['profiles']['New site'] = {'host': 'example'}
other.save()
mb._record_result(job, True, 'all good', spath)
after = mod_sites.SiteStore(spath).data
check('backups: saving the result keeps a site added in the window meanwhile',
      'New site' in after['profiles'] and after['settings']['backups'][0]['last_result'] == 'OK: all good',
      list(after['profiles']))

# ------------------------------------------------------------- 12. safe overwrite (setting)
big12 = os.urandom(3_000_000)
pc12 = os.path.join(D, 'pc12', 'Safe')
put(os.path.join(pc12, 'serverconfig.xml'), big12, 1_600_000_000)
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
core._FtpLog.putline = _count_putline
cmds.clear()
core.Uploader(lambda: core.make_remote(S), Logs(), workers=1).run([pc12], '/')
check('safe overwrite off (default): no rename steps', 'RNFR' not in cmds and read(srv_path('Safe', 'serverconfig.xml')) == big12)
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
cmds.clear()
core.Uploader(lambda: core.make_remote(S), Logs(), workers=1, safe_overwrite=True).run([pc12], '/')
check('safe overwrite on: the new file replaces the old one, no temporary file left',
      read(srv_path('Safe', 'serverconfig.xml')) == big12 and os.listdir(srv_path('Safe')) == ['serverconfig.xml']
      and cmds.count('RNFR') == 1, os.listdir(srv_path('Safe')))
check('safe overwrite on: the file keeps its date',
      int(os.path.getmtime(srv_path('Safe', 'serverconfig.xml'))) == 1_600_000_000)
core._FtpLog.putline = _orig_putline

# cancel half-way through: the old file must still be there, whole
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
cancel12 = threading.Event()


class CancelHalfway(core.Reporter):
    def file_progress(self, name, done, total):
        if 0 < done < total and done > total // 3:
            cancel12.set()


core.Uploader(lambda: core.make_remote(S), CancelHalfway(), cancel12, workers=1, safe_overwrite=True).run([pc12], '/')
time.sleep(0.5)
check('safe overwrite: a cancel half-way leaves the old file untouched and no temporary file',
      cancel12.is_set() and read(srv_path('Safe', 'serverconfig.xml')) == b'OLD CONFIG'
      and os.listdir(srv_path('Safe')) == ['serverconfig.xml'], os.listdir(srv_path('Safe')))
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
cancel12.clear()
core.Uploader(lambda: core.make_remote(S), CancelHalfway(), cancel12, workers=1).run([pc12], '/')
time.sleep(0.5)
check('(without it, the same cancel leaves the server with no config at all)',
      not os.path.exists(srv_path('Safe', 'serverconfig.xml')) or read(srv_path('Safe', 'serverconfig.xml')) != b'OLD CONFIG')


class NoRenameOver(core.FtpRemote):
    """Like IIS: RNTO onto an existing file is refused."""
    def rename(self, old, new):
        if os.path.exists(srv_path(*new.strip('/').split('/'))):
            raise ftplib.error_perm('553 File exists.')
        return super().rename(old, new)


put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
res = core.Uploader(lambda: NoRenameOver(S), Logs(), workers=1, safe_overwrite=True).run([pc12], '/')
check('safe overwrite works on servers that refuse to rename over a file',
      not res.failed and read(srv_path('Safe', 'serverconfig.xml')) == big12
      and os.listdir(srv_path('Safe')) == ['serverconfig.xml'], (res.failed, os.listdir(srv_path('Safe'))))

# ------------------------------------------------------------- 13. safe overwrite: the swap itself fails
class SwapDrops(NoRenameOver):
    """Refuses rename over a file (like IIS), and the connection dies right when the finished
    temporary file is being moved into place. Nothing else works on this connection after that."""
    dead = False
    drops = []

    def connect(self):
        self.dead = False          # a reconnect gets a working connection again
        return super().connect()

    def rename(self, old, new):
        if self.dead:
            raise ConnectionResetError('connection lost')
        if old.endswith(core.SAFE_SUFFIX) and not os.path.exists(srv_path(*new.strip('/').split('/'))) \
                and len(SwapDrops.drops) < SwapDrops.limit:
            SwapDrops.drops.append(new)
            self.dead = True
            raise ConnectionResetError('connection lost')
        return super().rename(old, new)

    def remove(self, path):
        if self.dead:
            raise ConnectionResetError('connection lost')
        return super().remove(path)


def safe_dir():
    return sorted(os.listdir(srv_path('Safe')))


for limit, retries, label in ((1, 0, 'no retries left'), (1, 3, 'with retries')):
    SwapDrops.drops, SwapDrops.limit = [], limit
    shutil.rmtree(srv_path('Safe'), ignore_errors=True)
    put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
    res = core.Uploader(lambda: SwapDrops(S), Logs(), retry_delay=0.1, retries=retries, workers=1,
                        safe_overwrite=True).run([pc12], '/')
    cur = read(srv_path('Safe', 'serverconfig.xml')) if os.path.exists(srv_path('Safe', 'serverconfig.xml')) else None
    if retries == 0:
        check(f'safe overwrite, swap interrupted ({label}): the old file is still there under its own name',
              SwapDrops.drops and cur == b'OLD CONFIG' and res.failed, (cur and cur[:12], safe_dir()))
    else:
        check(f'safe overwrite, swap interrupted ({label}): the new file ends up in place',
              SwapDrops.drops and cur == big12 and not res.failed, (cur and cur[:12], safe_dir()))
    check(f'safe overwrite, swap interrupted ({label}): no leftover backup copy',
          not any(n.endswith('.maddrop-old') for n in safe_dir()), safe_dir())



class SwapRefusedOnce(NoRenameOver):
    """The move into place is refused once (550), the connection stays fine."""
    hits = []

    def rename(self, old, new):
        if old.endswith(core.SAFE_SUFFIX) and not SwapRefusedOnce.hits \
                and not os.path.exists(srv_path(*new.strip('/').split('/'))):
            SwapRefusedOnce.hits.append(new)
            raise ftplib.error_perm('550 Rename failed.')
        return super().rename(old, new)


shutil.rmtree(srv_path('Safe'), ignore_errors=True)
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
logs13 = Logs()
res = core.Uploader(lambda: SwapRefusedOnce(S), logs13, retries=0, workers=1, safe_overwrite=True).run([pc12], '/')
check('safe overwrite, move into place refused: the old file is put straight back',
      SwapRefusedOnce.hits and read(srv_path('Safe', 'serverconfig.xml')) == b'OLD CONFIG' and res.failed
      and not any(n.endswith('.maddrop-old') for n in safe_dir()), safe_dir())

# Cancel exactly while the swap is under way (old file set aside, connection cut)
cancel13 = threading.Event()


class SwapCancelled(SwapDrops):
    def rename(self, old, new):
        if old.endswith(core.SAFE_SUFFIX) and not os.path.exists(srv_path(*new.strip('/').split('/'))):
            cancel13.set()
            self.dead = True
            raise ConnectionResetError('connection cut by Cancel')
        return super().rename(old, new)


SwapDrops.drops, SwapDrops.limit = [], 0
shutil.rmtree(srv_path('Safe'), ignore_errors=True)
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
res = core.Uploader(lambda: SwapCancelled(S), Logs(), cancel13, retries=3, retry_delay=0.1, workers=1,
                    safe_overwrite=True).run([pc12], '/')
time.sleep(0.5)
check('safe overwrite, Cancel during the swap: the old file is back under its name',
      res.cancelled and read(srv_path('Safe', 'serverconfig.xml')) == b'OLD CONFIG'
      and not any(n.endswith('.maddrop-old') for n in safe_dir()), safe_dir())

# a backup copy left by an earlier crash is in the way
shutil.rmtree(srv_path('Safe'), ignore_errors=True)
put(srv_path('Safe', 'serverconfig.xml'), b'OLD CONFIG')
put(srv_path('Safe', '.serverconfig.xml.maddrop-old'), b'EVEN OLDER')
res = core.Uploader(lambda: NoRenameOver(S), Logs(), workers=1, safe_overwrite=True).run([pc12], '/')
check('safe overwrite: a stale backup from an earlier crash does not block it',
      not res.failed and read(srv_path('Safe', 'serverconfig.xml')) == big12 and safe_dir() == ['serverconfig.xml'],
      (res.failed, safe_dir()))

# ------------------------------------------------------------- 14. data survives new versions
import types                 # noqa: E402
import moddrop_gui as gui    # noqa: E402

real_sys, real_app_dir = core.sys, core.app_dir
win_appdata = os.path.join(D, 'AppData', 'Roaming')
os.environ['APPDATA'] = win_appdata
core.sys = types.SimpleNamespace(platform='win32')
try:
    check('data lives in %APPDATA%\\MadDrop on Windows', core.data_dir() == Path(win_appdata) / 'MadDrop')
    port = Path(D) / 'usbstick'
    port.mkdir()
    (port / core.PORTABLE_MARKER).write_text('')
    core.app_dir = lambda: port
    check('portable.txt keeps data next to the app', core.data_dir() == port)
finally:
    core.sys, core.app_dir = real_sys, real_app_dir

# a PC where v2 and v3 were unzipped in Downloads (info typed into v3 last), now v4 starts
fake_home = Path(D) / 'home'
dl_dir = fake_home / 'Downloads'
for ver, sites, age in (('v2', {'Old': {'host': 'a'}}, 7200), ('v3', {'My server': {'host': 'b'}}, 60)):
    f = dl_dir / f'MadDrop-{ver}-source' / 'MadDrop'
    f.mkdir(parents=True)
    (f / core.PROFILE_FILE_NAME).write_text(json.dumps({'profiles': sites, 'settings': {'conflict': 'skip'}}))
    (f / core.KNOWN_HOSTS_FILE_NAME).write_text('{"sftp|b|22": {"fp": "x"}}')
    for x in f.iterdir():
        os.utime(x, (time.time() - age,) * 2)
app_v4 = dl_dir / 'MadDrop-v4-source' / 'MadDrop'
app_v4.mkdir(parents=True)
data14 = Path(D) / 'appdata14'
data14.mkdir()
old_home = os.environ.get('HOME')
os.environ['HOME'] = str(fake_home)
try:
    gui._adopt_old_data(app_v4, data14)
    got14 = json.loads((data14 / core.PROFILE_FILE_NAME).read_text())
    check('first start of a new version brings the latest saved sites and settings along',
          got14['profiles'] == {'My server': {'host': 'b'}} and got14['settings']['conflict'] == 'skip', got14)
    check('trusted servers come along too', (data14 / core.KNOWN_HOSTS_FILE_NAME).is_file())
    # typed into v4 since; an older copy elsewhere must not replace it on the next start
    (data14 / core.PROFILE_FILE_NAME).write_text(json.dumps({'profiles': {'Added in v4': {}}}))
    gui._adopt_old_data(app_v4, data14)
    check('later starts never overwrite what is already saved',
          'Added in v4' in json.loads((data14 / core.PROFILE_FILE_NAME).read_text())['profiles'])
finally:
    if old_home is None:
        os.environ.pop('HOME', None)
    else:
        os.environ['HOME'] = old_home

# ------------------------------------------------------------- 15. Import from MadDrop…
old_file = Path(D) / 'old_copy' / core.PROFILE_FILE_NAME
old_file.parent.mkdir()
old_file.write_text(json.dumps({
    'profiles': {
        'My server': {'protocol': 'FTP', 'host': 'Game.Example', 'port': 8821, 'username': 'chuck',
                      'folder': 'Game servers', 'notes': 'mods in /Mods', 'password': 'hunter2'},
        'Test box': {'protocol': 'SFTP', 'host': 'test.example', 'port': 22, 'username': 'me',
                     'password_enc': 'fernet:not-readable-here'},
        'Dupe': {'protocol': 'SFTP', 'host': 'already.example', 'port': 22, 'username': 'x', 'password': 'pw'}},
    'folders': ['Game servers'],
    'settings': {'bookmarks': {'FTP|game.example|8821|chuck': ['/Mods', '/Saves']},
                 'backups': [{'id': 'b1', 'name': 'nightly', 'site': 'My server', 'remote': '/Saves',
                              'local': 'C:/bk', 'windows_task': True}]}}))
new_store = mod_sites.SiteStore(Path(D) / 'new_data' / core.PROFILE_FILE_NAME, backend='master')
(Path(D) / 'new_data').mkdir()
new_store.vault.set_master('pw')
new_store.put_site('Mine already', {'protocol': 'SFTP', 'host': 'already.example', 'port': 22, 'username': 'x'})
res15 = new_store.import_maddrop(old_file)
again = mod_sites.SiteStore(new_store.path, backend='master')
again.vault.unlock('pw')
check('import: sites come across with folder and notes',
      'My server' in again.data['profiles'] and again.data['profiles']['My server']['notes'] == 'mods in /Mods'
      and 'Game servers' in again.data['folders'], sorted(again.data['profiles']))
check('import: the saved password comes across (and is encrypted, not plain)',
      again.password('My server') == 'hunter2' and 'password' not in again.data['profiles']['My server'])
check('import: a password this PC cannot read is skipped with a note, the site still comes',
      'Test box' in again.data['profiles'] and not again.has_password('Test box')
      and any('Test box' in x and 'password' in x for x in res15.skipped), res15.skipped)
check('import: a site you already have is not duplicated, but gets its missing password',
      'Dupe' not in again.data['profiles'] and again.password('Mine already') == 'pw', sorted(again.data['profiles']))
check('import: bookmarks and backup jobs come across (scheduled-task flag off until set up again)',
      again.data['settings']['bookmarks']['FTP|game.example|8821|chuck'] == ['/Mods', '/Saves']
      and again.data['settings']['backups'][0]['site'] == 'My server'
      and again.data['settings']['backups'][0]['windows_task'] is False)
again.import_maddrop(old_file)
check('import: importing the same file twice adds nothing', sorted(mod_sites.SiteStore(new_store.path).data['profiles'])
      == sorted(again.data['profiles']) and len(again.data['settings']['backups']) == 1)
try:
    bad = Path(D) / 'not_sites.json'
    bad.write_text('{"hello": 1}')
    again.import_maddrop(bad)
    check('import: a file that is not a sites file is refused clearly', False)
except ValueError as e:
    check('import: a file that is not a sites file is refused clearly', 'sites file' in str(e), str(e))

# ------------------------------------------------------------- 16. faster small files: pipelining
pc16 = os.path.join(D, 'pc16', 'Fast')
for i in range(12):
    put(os.path.join(pc16, f'f{i}.xml'), b'x' * (100 + i), 1_600_000_000 + i)
res = core.Uploader(lambda: core.make_remote(S), Logs(), workers=3).run([pc16], '/')
dated = all(int(os.path.getmtime(srv_path('Fast', f'f{i}.xml'))) == 1_600_000_000 + i for i in range(12))
check('pipelined dates: every file uploaded and keeps its date', not res.failed and dated, res.summary())

# a server that wants the data connection BEFORE the command (answers 425 otherwise)
strict_auth = DummyAuthorizer()
strict_auth.add_user('u', 'p', ROOT, perm='elradfmwMT')


def no_data_connection(h) -> bool:
    """Has the client not opened the data connection yet? One that is open but that pyftpdlib has not
    accepted yet counts as open (else a busy PC gets a 425 for the right order too)."""
    acc = h._dtp_acceptor
    return h.data_channel is None and not (acc is not None and select.select([acc.socket], [], [], 0)[0])


_create_connection = socket.create_connection


def slow_create_connection(*a, **k):
    """Connecting takes a moment, as on a network: a command sent before it always arrives first."""
    time.sleep(0.03)
    return _create_connection(*a, **k)


class StrictOrder(FTPHandler):
    refused = []

    def ftp_STOR(self, file, mode='w'):
        if no_data_connection(self):
            StrictOrder.refused.append(file)
            self._shutdown_connecting_dtp()
            self.respond('425 Open the data connection first.')
            return
        return super().ftp_STOR(file, mode)


strict = ThreadedFTPServer(('127.0.0.1', 0), type('HS', (StrictOrder,), {
    'authorizer': strict_auth, 'passive_ports': range(32900, 33000)}))
threading.Thread(target=strict.serve_forever, daemon=True).start()
SS = core.ConnectionSettings('FTP', '127.0.0.1', strict.socket.getsockname()[1], 'u', 'p')
shutil.rmtree(srv_path('Fast'), ignore_errors=True)
rep16 = Logs()
# which order each data connection was opened in (seen from MadDrop's side: the server's own view
# races - a data connection already open may not be registered yet when the command arrives)
orders = []
_orig_open = core._FtpLog._open_data


def _spy_open(self, cmd, rest=None):
    orders.append(bool(self.passiveserver and self.early_cmd))
    return _orig_open(self, cmd, rest)


core._FtpLog._open_data = _spy_open
socket.create_connection = slow_create_connection
res = core.Uploader(lambda: core.make_remote(SS), rep16, workers=3, retry_delay=0.1).run([pc16], '/')
check('a server that wants the old order: MadDrop switches back and every file arrives',
      not res.failed and len(os.listdir(srv_path('Fast'))) == 12, (res.summary(), len(StrictOrder.refused)))
first_run_early = sum(orders)
orders.clear()
shutil.rmtree(srv_path('Fast'), ignore_errors=True)
core.Uploader(lambda: core.make_remote(SS), Logs(), workers=3, retry_delay=0.1).run([pc16], '/')
core._FtpLog._open_data = _orig_open
socket.create_connection = _create_connection
check('... and remembers it for every connection to that server (no new-order attempts afterwards)',
      ('127.0.0.1', SS.port) in core._EARLY_REFUSED and 0 < first_run_early <= 3 and not any(orders),
      (first_run_early, sum(orders)))
# (not close_all(): pyftpdlib servers share one IOLoop - it would stop the main test server too)


class NoMfmt(FTPHandler):
    def ftp_MFMT(self, path, timeval=''):
        self.respond('502 MFMT not here.')


nom = ThreadedFTPServer(('127.0.0.1', 0), type('HM', (NoMfmt,), {
    'authorizer': strict_auth, 'passive_ports': range(33000, 33100)}))
threading.Thread(target=nom.serve_forever, daemon=True).start()
SM = core.ConnectionSettings('FTP', '127.0.0.1', nom.socket.getsockname()[1], 'u', 'p')
shutil.rmtree(srv_path('Fast'), ignore_errors=True)
rep16 = Logs()
res = core.Uploader(lambda: core.make_remote(SM), rep16, workers=1).run([pc16], '/')
said = [l for l in rep16.lines if 'cannot set file dates' in l]
check('pipelined date refused (502): files still arrive, dates switched off once, said once',
      not res.failed and len(os.listdir(srv_path('Fast'))) == 12 and len(said) == 1, (res.summary(), len(said)))
# (not close_all(): pyftpdlib servers share one IOLoop - it would stop the main test server too)

# ------------------------------------------------------------- 17. delete on several connections
def make_tree(top, n=120):
    for i in range(n):
        put(srv_path(top, f'sub{i % 4}', f'deep{i % 3}', f'x{i}.xml'), b'x')
    put(srv_path(top, 'top.xml'), b't')


class DelRep(core.Reporter):
    def __init__(self):
        self.prog, self.conns = [], []

    def delete_progress(self, done, total, scanning):
        self.prog.append((done, total, scanning))

    def connections(self, a, w):
        self.conns.append(a)


make_tree('Del')
put(srv_path('Keep.xml'), b'k')
dr = DelRep()
res = core.delete_many(lambda: core.make_remote(S), [('/Del', True)], dr, workers=4)
check('delete: a folder with nested folders is removed completely on several connections',
      not os.path.exists(srv_path('Del')) and os.path.exists(srv_path('Keep.xml')) and not res.failed
      and res.deleted == 121 + 1 + 4 + 12 and max(dr.conns) == 4, (res.summary(), max(dr.conns or [0])))
check('delete: progress reaches all files', dr.prog and dr.prog[-1][:2] == (121, 121) and not dr.prog[-1][2],
      dr.prog[-1:])

# a server that allows only 2 logins at once
seen = []


def two_logins():
    seen.append(1)
    return core.make_remote(S) if len(seen) <= 2 else SlowRefused(S)


make_tree('Del2', 40)
res = core.delete_many(two_logins, [('/Del2', True), ('/Keep.xml', False)], DelRep(), workers=5)
check('delete: refused extra logins just mean fewer connections',
      not os.path.exists(srv_path('Del2')) and not os.path.exists(srv_path('Keep.xml')) and not res.failed,
      res.summary())


class DenyOne(core.FtpRemote):
    def remove(self, path):
        if path.endswith('x7.xml'):
            raise ftplib.error_perm('550 Permission denied.')
        return super().remove(path)


make_tree('Del3', 40)
res = core.delete_many(lambda: DenyOne(S), [('/Del3', True)], DelRep(), workers=3)
left = [str(p.relative_to(srv_path('Del3'))) for p in Path(srv_path('Del3')).rglob('*')] \
    if os.path.exists(srv_path('Del3')) else []
check('delete: a file that cannot be deleted is reported; its folders stay, everything else goes',
      [f for f, _ in res.failed] == ['/Del3/sub3/deep1/x7.xml'] and sorted(left) ==
      ['sub3', 'sub3/deep1', 'sub3/deep1/x7.xml'], (res.failed, sorted(left)))

make_tree('Del4', 200)
cancel17 = threading.Event()
removed17 = []


class CancelAfter30(core.FtpRemote):
    """Presses Cancel right after the 30th file is deleted (from inside the delete, so a fast
    machine cannot finish everything before the Cancel lands)."""
    def remove(self, path):
        super().remove(path)
        removed17.append(path)
        if len(removed17) >= 30:
            cancel17.set()


res = core.delete_many(lambda: CancelAfter30(S), [('/Del4', True)], DelRep(), cancel17, workers=3)
remaining = sum(1 for _ in Path(srv_path('Del4')).rglob('*.xml'))
check('delete: Cancel stops it part-way, and says so', res.cancelled and 0 < remaining < 201, (res.summary(), remaining))

# ------------------------------------------------------------- 18. scripts refused in binary mode
class NoBinaryScripts(FTPHandler):
    """Like some game hosts: .bat / .sh refused in binary mode ("550 Access denied"), accepted in
    text mode (which is how many FTP programs send them)."""
    refused = []

    def ftp_STOR(self, file, mode='w'):
        if file.lower().endswith(('.bat', '.sh')) and self._current_type == 'i':
            NoBinaryScripts.refused.append(os.path.basename(file))
            self._shutdown_connecting_dtp()
            self.respond('550 %s: Access denied.' % os.path.basename(file))
            return
        return super().ftp_STOR(file, mode)


nbs = ThreadedFTPServer(('127.0.0.1', 0), type('HB', (NoBinaryScripts,), {
    'authorizer': strict_auth, 'passive_ports': range(33100, 33200)}))
threading.Thread(target=nbs.serve_forever, daemon=True).start()
SB = core.ConnectionSettings('FTP', '127.0.0.1', nbs.socket.getsockname()[1], 'u', 'p')
pc18 = os.path.join(D, 'pc18', 'MadColony', 'Source')
bat = b'@echo off\r\nrem build the mod\r\n' + b'x' * 20000 + b'\r\n'   # one long line too
sh = b'#!/bin/sh\necho build\n'
put(os.path.join(pc18, 'build.bat'), bat)
put(os.path.join(pc18, 'build.sh'), sh)
put(os.path.join(pc18, 'Mod.cs'), b'class Mod {}\n')
put(os.path.join(pc18, 'tool.bat'), b'MZ\x00\x01 not really text')
logs18 = Logs()
res = core.Uploader(lambda: core.make_remote(SB), logs18, workers=2).run([os.path.dirname(pc18)], '/')
got = lambda n: read(srv_path('MadColony', 'Source', n)) if os.path.exists(srv_path('MadColony', 'Source', n)) else None
# (text mode lets the SERVER store line ends its own way: this Linux test server keeps LF, a
# Windows host keeps CRLF)
check('scripts the server refuses in binary mode are sent in text mode',
      got('build.bat') is not None and got('build.bat').replace(b'\r\n', b'\n') == bat.replace(b'\r\n', b'\n')
      and got('build.sh') == sh, (res.failed, (got('build.bat') or b'')[:40]))
check('... other files still go in binary mode, untouched', got('Mod.cs') == b'class Mod {}\n'
      and NoBinaryScripts.refused.count('Mod.cs') == 0)
check('... the Log says why', any('text mode' in l and 'build.bat' in l for l in logs18.lines))
check('... a file that is not text is never converted: it fails with the server\'s reason',
      [f for f, _ in res.failed] == ['MadColony/Source/tool.bat'] and 'Access denied' in res.failed[0][1]
      and got('tool.bat') is None, res.failed)

# ---- speed: fewer round trips, and several connections for work one used to do alone ----------
class SendsLog(Logs):
    def __init__(self):
        super().__init__()
        self.scans = []
        self.events = []

    def scan_done(self, folders, files, skipped):
        self.scans.append((folders, files))

    def file_event(self, name, status, size):
        self.events.append((name, status))


r = core.make_remote(S)
r.connect()
with r.ftp.transfercmd('LIST /') as dc:
    nodelay = [sk.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) for sk in (r.ftp.sock, dc)]
r.close()
check('small packets are not held back (TCP_NODELAY on control and data connections)', all(nodelay), nodelay)
said = []
r = core.make_remote(S)
r.log = said.append
r.connect()
r.close()
check('a further connection does not ask FEAT and PWD again',
      not any(x.startswith(('> FEAT', '> PWD')) for x in said) and r._mlsd_ok and r.preserves_mtime, said)

# a server tree with many folders: listed by all connections, reported once, nothing missing
for i in range(24):
    put(srv_path('Tree', f'a{i % 4}', f'b{i}', 'f.xml'), b'%d' % i)
os.makedirs(srv_path('Tree', 'empty'))
want = {os.path.relpath(os.path.join(c, f), srv_path('Tree')): read(os.path.join(c, f))
        for c, _, fs in os.walk(srv_path('Tree')) for f in fs}
listers = set()
orig_listdir = core.FtpRemote.listdir


def slow_listdir(self, path):
    listers.add(threading.current_thread().name)
    time.sleep(0.02)
    if path.endswith('/a1/b5') and slow_listdir.refuse:
        raise ftplib.error_perm('550 no')
    return orig_listdir(self, path)


slow_listdir.refuse = False
core.FtpRemote.listdir = slow_listdir
try:
    for w in (1, 4):
        listers.clear()
        rep = SendsLog()
        out = os.path.join(D, f'tree{w}')
        res = core.Downloader(lambda: core.make_remote(S), rep, workers=w).run([('/Tree', True, 0)], out)
        got = {os.path.relpath(os.path.join(c, f), os.path.join(out, 'Tree')): read(os.path.join(c, f))
               for c, _, fs in os.walk(os.path.join(out, 'Tree')) for f in fs}
        check(f'download of a folder tree, {w} connection(s): complete, scan reported once at the end',
              got == want and not res.failed and rep.scans == [(30, 24)] and res.folders == 30
              and os.path.isdir(os.path.join(out, 'Tree', 'empty')) and (len(listers) > 1) == (w > 1),
              (res.failed, rep.scans, res.folders, len(listers)))
    slow_listdir.refuse = True
    res = core.Downloader(lambda: core.make_remote(S), Logs(), workers=4).run([('/Tree', True, 0)],
                                                                             os.path.join(D, 'tree_bad'))
    check('... a folder that cannot be listed is reported, the rest still arrives',
          [f for f, _ in res.failed] == ['Tree/a1/b5/'] and len(res.downloaded) == 23, res.failed)
    slow_listdir.refuse = False

    r = core.make_remote(S)
    r.connect()
    alone = sy.scan_remote(r, '/Tree')
    listers.clear()
    helped = sy.scan_remote(r, '/Tree', make_remote=lambda: core.make_remote(S), workers=4)
    check('sync compare: several connections list the server and see the same',
          helped == alone and len(alone) == 53 and len(listers) > 1, (len(helped), len(listers)))

    def refused():
        raise ConnectionRefusedError('no more logins')
    check('... a server that refuses extra logins is still listed completely',
          sy.scan_remote(r, '/Tree', make_remote=refused, workers=4) == alone)
    r.close()
finally:
    core.FtpRemote.listdir = orig_listdir

# sync: server deletions go through delete_many; one that fails is reported under its own name
put(srv_path('SyncDel', 'gone.xml'), b'x')
put(srv_path('SyncDel', 'old', 'deep', 'x.xml'), b'x')
put(srv_path('SyncDel', 'locked', 'deep', 'y.xml'), b'y')
orig_remove = core.FtpRemote.remove


def remove(self, path):
    if path.endswith('y.xml'):
        raise ftplib.error_perm('550 in use')
    return orig_remove(self, path)


core.FtpRemote.remove = remove
try:
    items = [sy.SyncItem('gone.xml', 'delete', 'delete_remote'), sy.SyncItem('old', 'delete', 'delete_remote', True),
             sy.SyncItem('locked', 'delete', 'delete_remote', True)]
    out = sy.apply(items, D, '/SyncDel', lambda: core.make_remote(S), workers=3)
finally:
    core.FtpRemote.remove = orig_remove
check('sync deletes server files and folders; a failure is reported once, for the ticked item',
      out.deleted == 2 and [f for f, _ in out.failed] == ['locked']
      and sorted(os.listdir(srv_path('SyncDel'))) == ['locked'], (out.deleted, out.failed))

# uploads: a big file does not wait behind the small ones
pc19 = os.path.join(D, 'pc19', 'Mix')
for i in range(30):
    put(os.path.join(pc19, f'a{i:02d}.xml'), b'x' * 100)
for n in ('y.bin', 'z.bin'):
    put(os.path.join(pc19, n), os.urandom(core.BIG_FILE + 7))
rep = SendsLog()
up = core.Uploader(lambda: core.make_remote(S), rep, workers=3)
res = up.run([pc19], '/')
starts = [n for n, st in rep.events if st == 'start']
check('a big file is sent alongside the small ones, not after them',
      not res.failed and len(res.uploaded) == 32 and starts.index('Mix/y.bin') < 25
      and all(read(srv_path('Mix', n)) == read(os.path.join(pc19, n)) for n in ('y.bin', 'z.bin'))
      and up.big_busy == 0 and up.holding == 0, starts)

# FTPS: the TLS hello goes out before the server's 150, and the end of an upload is confirmed by the
# 226 alone - every byte must still arrive, and a refused command must not put replies out of step
from cryptography import x509                                          # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization       # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec               # noqa: E402
from pyftpdlib.handlers import TLS_FTPHandler                          # noqa: E402

key = ec.generate_private_key(ec.SECP256R1())
cn = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, 'localtest')])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (x509.CertificateBuilder().subject_name(cn).issuer_name(cn).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2)).sign(key, hashes.SHA256()))
pem = os.path.join(D, 'ftps.pem')
put(pem, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))


class StrictOrderTLS(TLS_FTPHandler):
    """Wants the data connection before the command, like StrictOrder."""

    def ftp_STOR(self, file, mode='w'):
        if no_data_connection(self):
            self._shutdown_connecting_dtp()
            self.respond('425 Open the data connection first.')
            return
        return super().ftp_STOR(file, mode)


core.TRUST = core.TrustStore(Path(D) / 'known.json')
socket.create_connection = slow_create_connection
for label, base in (('FTPS', TLS_FTPHandler), ('FTPS, server wanting the classic order', StrictOrderTLS)):
    tls_srv = ThreadedFTPServer(('127.0.0.1', 0), type('HT', (base,), {
        'authorizer': auth, 'certfile': pem, 'tls_control_required': True, 'tls_data_required': True,
        'passive_ports': range(33300, 33500)}))
    threading.Thread(target=tls_srv.serve_forever, daemon=True).start()
    ST = core.ConnectionSettings('FTPS', '127.0.0.1', tls_srv.socket.getsockname()[1], 'u', 'p')
    try:
        core.make_remote(ST).connect()
    except core.TrustError as e:
        core.TRUST.accept(e.kind, e.host, e.port, e.fingerprint, e.key_type)
    top = f'Tls{ST.port}'
    pc20 = os.path.join(D, 'pc20', top)
    for size in (0, 1, 16384, 16385, core.CHUNK, 3 * core.CHUNK + 5, 6000001):
        put(os.path.join(pc20, f'{size}.bin'), os.urandom(size))
    res = core.Uploader(lambda: core.make_remote(ST), Logs(), workers=3, retry_delay=0.1).run([pc20], '/')
    back = core.Downloader(lambda: core.make_remote(ST), Logs(), workers=3, retry_delay=0.1).run(
        [('/' + top, True, 0)], os.path.join(D, 'tls_back'))
    same = [n for n in os.listdir(pc20) if f'{top}/{n}' in res.uploaded and f'{top}/{n}' in back.downloaded
            and read(os.path.join(pc20, n)) == read(srv_path(top, n))
            == read(os.path.join(D, 'tls_back', top, n))]
    check(f'{label}: uploads and downloads of every size are byte-identical',
          len(same) == 7 and not res.failed and not back.failed, (sorted(same), res.failed, back.failed))
r = core.make_remote(ST)
r.connect()
refusals = 0
for _ in range(2):
    try:
        r.upload(os.path.join(pc20, '1.bin'), '/no/such/folder/1.bin', lambda n: None)
    except ftplib.error_perm:
        refusals += 1
r.upload(os.path.join(pc20, '16385.bin'), f'/{top}/after.bin', lambda n: None)
check('FTPS: after a refused upload the connection carries on in step',
      refusals == 2 and read(srv_path(top, 'after.bin')) == read(os.path.join(pc20, '16385.bin'))
      and r.pwd() == '/', refusals)
r.close()
socket.create_connection = _create_connection

# ---- connections stay open between jobs ----------------------------------------------------------
class Counting(FTPHandler):
    logins = 0
    limit = 99
    live = set()

    def ftp_PASS(self, line):
        if len(Counting.live) >= Counting.limit:
            self.respond('530 Too many connections for this user.')
            return
        return super().ftp_PASS(line)

    def on_login(self, username):
        Counting.logins += 1
        Counting.live.add(self)

    def on_disconnect(self):
        Counting.live.discard(self)


pool_srv = ThreadedFTPServer(('127.0.0.1', 0), type('HP', (Counting,), {
    'authorizer': auth, 'passive_ports': range(33500, 33700)}))
threading.Thread(target=pool_srv.serve_forever, daemon=True).start()
SP = core.ConnectionSettings('FTP', '127.0.0.1', pool_srv.socket.getsockname()[1], 'u', 'p')


def idle():
    return [e[2] for e in core.POOL._idle if e[1] == SP]


def job(to, **k):
    return core.Uploader(lambda: core.PooledRemote(SP), Logs(), workers=3, retry_delay=0.1, **k).run([pc21], to)


pc21 = os.path.join(D, 'pc21', 'Pool')
for i in range(12):
    put(os.path.join(pc21, f'{i}.xml'), b'%d' % i * 500, 1700000000 + i * 10)
a = job('/p1')
n1 = Counting.logins
os.rename(srv_path('p1'), srv_path('p1_moved'))        # nothing remembered about folders may survive
b = job('/p1')
back = core.Downloader(lambda: core.PooledRemote(SP), Logs(), workers=3).run([('/p1', True, 0)], os.path.join(D, 'pool_dl'))
check('the next jobs use the connections of the first: no new logins',
      not (a.failed or b.failed or back.failed) and 1 <= n1 <= 3 and Counting.logins <= 3 and len(idle()) <= 3
      and all(read(os.path.join(pc21, f'{i}.xml')) == read(os.path.join(D, 'pool_dl', 'p1', 'Pool', f'{i}.xml'))
              for i in range(12)), (n1, Counting.logins, len(idle())))
check('... and every date was set before the job ended',
      all(int(os.stat(srv_path('p1', 'Pool', f'{i}.xml')).st_mtime) == 1700000000 + i * 10 for i in range(12)))

for r in idle():                                       # the server / router dropped them while idle
    r.ftp.sock.shutdown(socket.SHUT_RDWR)
n = Counting.logins
t0 = time.time()
c = job('/p2')
check('connections that died while idle are replaced without a failed file or a retry wait',
      not c.failed and Counting.logins > n and time.time() - t0 < 3, (c.failed, Counting.logins - n))

silent = idle()[-1]                                    # one that no longer answers, idle for a while
core.POOL._idle = [(t - 60, st, r) for t, st, r in core.POOL._idle]
silent.still_alive = lambda ask: ask and (_ for _ in ()).throw(socket.timeout('timed out'))
check('... also one that just stops answering', not job('/p3').failed and silent not in idle())

pr = core.PooledRemote(SP)
pr.connect()
stop = threading.Event()
put(os.path.join(D, 'pool_big.bin'), os.urandom(3000000))
try:
    pr.upload(os.path.join(D, 'pool_big.bin'), '/half.bin', lambda n: stop.set(), stop)
except core.CancelledError:
    pass
broken = pr._r
pr.close()
check('a connection cut off in the middle of a file is not kept', broken not in idle() and not broken.connected)
pr = core.PooledRemote(SP)
pr.connect()
try:
    pr.remove('/not/there.txt')
except ftplib.error_perm:
    pass
fine = pr._r
pr.close()
check('... one where the server only refused a command is', fine in idle())

job('/p4')
kept = len(idle())
Counting.limit = len(Counting.live)                 # the server is full - with our idle logins
r = core.make_remote(core.ConnectionSettings('FTP', '127.0.0.1', SP.port, 'u', 'p'))
r.connect()
check('a server that is full gets the idle logins back, and the new connection gets in',
      kept > 0 and r.pwd() == '/' and not idle(), kept)
r.close()
Counting.limit = 99
job('/p5')
core.POOL_IDLE = 0.4
end = time.time() + 8
while (idle() or Counting.live) and time.time() < end:
    time.sleep(0.05)
check('idle connections log out by themselves', not idle() and not Counting.live, (len(idle()), len(Counting.live)))
core.POOL_IDLE = 120.0

# ---- a host that splits its error texts over two lines without marking them as multi-line -------
class SplitErrors(FTPHandler):
    proto_cmds = {k: v for k, v in FTPHandler.proto_cmds.items() if k not in ('MLSD', 'MLST', 'MFMT')}

    def respond(self, resp, *a, **k):
        if resp.startswith('5'):
            resp += '\r\nThe system cannot find the file specified.'
        return super().respond(resp, *a, **k)


import mod_tools as mt                                                 # noqa: E402

split_srv = ThreadedFTPServer(('127.0.0.1', 0), type('HX', (SplitErrors,), {
    'authorizer': auth, 'passive_ports': range(33700, 33800)}))
threading.Thread(target=split_srv.serve_forever, daemon=True).start()
SX = core.ConnectionSettings('FTP', '127.0.0.1', split_srv.socket.getsockname()[1], 'u', 'p')
put(srv_path('Saves', 'admin.xml'), b'<admin/>')
opened = []
em = mt.EditManager(lambda: core.PooledRemote(SX), opener=lambda p: opened.append(read(p)),
                    temp_root=os.path.join(D, 'edit'))
try:
    es = em.start('/Saves/admin.xml')
    put(es.local, b'<admin changed="1"/>')
    em.sync_now(es.key)
    err = es.error
except Exception as e:
    err = repr(e)
em.stop_all()
check('Edit in place opens and saves on a host that splits its error texts over two lines',
      opened == [b'<admin/>'] and not err and read(srv_path('Saves', 'admin.xml')) == b'<admin changed="1"/>',
      (opened, err))
r = core.make_remote(SX)
r.connect()
steps = [r.stat('/Saves/none.xml'), r.is_dir('/Saves'), r.is_dir('/Saves/admin.xml'), r.file_size('/Saves/admin.xml'),
         [e.name for e in r.listdir('/Saves')], r.pwd()]
r.close()
check('... and every answer still belongs to its own command',
      steps[0] is None and steps[1:4] == [True, False, 20] and steps[4] == ['admin.xml'], steps)

# ---- a host that answers a CWD to a file with a text that has no reply code at all ---------------
class NoCodes(SplitErrors):
    seen = []

    def respond(self, resp, *a, **k):
        if resp.startswith('5'):
            self.push('The system cannot find the file specified.\r\n')
            return
        return FTPHandler.respond(self, resp, *a, **k)

    def pre_process_command(self, line, cmd, arg):
        NoCodes.seen.append(cmd)
        return super().pre_process_command(line, cmd, arg)


nc_srv = ThreadedFTPServer(('127.0.0.1', 0), type('HN', (NoCodes,), {
    'authorizer': auth, 'passive_ports': range(33800, 33900)}))
threading.Thread(target=nc_srv.serve_forever, daemon=True).start()
SN = core.ConnectionSettings('FTP', '127.0.0.1', nc_srv.socket.getsockname()[1], 'u', 'p')
put(srv_path('Saves', 'admin.xml'), b'<admin/>')
core.NO_REPLY, core.LATE_REPLY = 0.4, 0.8
opened, err = [], ''
em = mt.EditManager(lambda: core.PooledRemote(SN), opener=lambda p: opened.append(read(p)),
                    temp_root=os.path.join(D, 'edit2'))
try:
    es = em.start('/Saves/admin.xml')
    put(es.local, b'<admin changed="2"/>')
    em.sync_now(es.key)
    err = es.error
except Exception as e:
    err = repr(e)
em.stop_all()
check('Edit in place works on a host whose errors have no reply code, without a CWD to the file',
      opened == [b'<admin/>'] and not err and read(srv_path('Saves', 'admin.xml')) == b'<admin changed="2"/>'
      and 'CWD' not in NoCodes.seen, (opened, err, NoCodes.seen))
r = core.make_remote(SN)
r.connect()
steps = [r.is_dir('/Saves/admin.xml'), r.is_dir('/Saves'), r.file_size('/Saves/admin.xml'), r.stat('/Saves/none.xml'),
         r.stat('/Saves/admin.xml').size, [e.name for e in r.listdir('/Saves')], r.pwd()]
r.close()
check('... a text without a code counts as a refusal, and the next answers are read correctly',
      steps[:3] == [False, True, 20] and steps[3] is None and steps[4] == 20 and steps[5] == ['admin.xml'], steps)
core.NO_REPLY, core.LATE_REPLY = 2.0, 8.0

# importing the sitemanager.xml of another FTP program
sm = again.import_sitemanager('<X><Servers><Folder>Games<Server><Host>h.example</Host><Port>2121</Port>'
                              '<Protocol>0</Protocol><User>u</User><Pass encoding="base64">cHc=</Pass>'
                              '<Logontype>1</Logontype><Name>Imported one</Name><RemoteDir>1 0 4 Mods</RemoteDir>'
                              '</Server></Folder></Servers></X>')
prof = again.data['profiles'].get('Imported one', {})
check('sites from another FTP program are imported with folder and password',
      sm.added == ['Imported one'] and prof.get('folder') == 'Imported sites/Games' and prof.get('port') == 2121
      and prof.get('remote_dir') == '/Mods' and again.password('Imported one') == 'pw', (sm, prof))

srv.close_all()
shutil.rmtree(D, ignore_errors=True)
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
