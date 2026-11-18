"""Regression tests that need no outside servers (a local pyftpdlib FTP server is started here).

    python tests/test_regressions.py

Covers: resume never appends to / keeps an older server file, resume still continues a real
partial upload, resumed downloads don't keep an older local copy, downloads keep the server's
date, sync compare catches same-size edits, a failed listing is not taken as an empty folder,
and one failed date-set doesn't switch dates off for the rest of the job."""
import errno
import ftplib
import os
import shutil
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
    failed = []

    def set_mtime(self, path, mtime):
        if not MfmtOnce.failed:
            MfmtOnce.failed.append(path)
            raise ConnectionResetError('link dropped')
        super().set_mtime(path, mtime)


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

srv.close_all()
shutil.rmtree(D, ignore_errors=True)
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
