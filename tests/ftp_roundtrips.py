"""Counts the FTP commands MadDrop sends per file (each command is one network round trip).
Starts a local FTP server; no outside servers needed.

    python tests/ftp_roundtrips.py [--list-only] [--latency MS]

--list-only makes the server hide MLSD/MLST, like many older game-host servers.
--latency delays every server reply by MS milliseconds, like a far-away server, and adds the
time each step took."""
import collections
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

LIST_ONLY = '--list-only' in sys.argv
LATENCY = float(sys.argv[sys.argv.index('--latency') + 1]) / 1000 if '--latency' in sys.argv else 0.0
FILES, FOLDERS = 200, 20

D = tempfile.mkdtemp(prefix='maddrop_rt_')
ROOT = os.path.join(D, 'ftproot')
os.makedirs(ROOT)
auth = DummyAuthorizer()
auth.add_user('u', 'p', ROOT, perm='elradfmwMT')
attrs = {'authorizer': auth, 'passive_ports': range(33000, 34500)}
if LIST_ONLY:
    attrs['proto_cmds'] = {k: v for k, v in FTPHandler.proto_cmds.items() if k not in ('MLSD', 'MLST')}
if LATENCY:
    def respond(self, resp, logfun=None, _orig=FTPHandler.respond):
        time.sleep(LATENCY)
        return _orig(self, resp) if logfun is None else _orig(self, resp, logfun)
    attrs['respond'] = respond
handler = type('H', (FTPHandler,), attrs)
srv = ThreadedFTPServer(('127.0.0.1', 0), handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
S = core.ConnectionSettings('FTP', '127.0.0.1', srv.socket.getsockname()[1], 'u', 'p')

counts = collections.Counter()
lock = threading.Lock()
orig_putline = core._FtpLog.putline


def putline(self, line):
    verb = line.split(' ', 1)[0].upper()
    with lock:
        counts[verb] += 1
    return orig_putline(self, line)


core._FtpLog.putline = putline

src = os.path.join(D, 'pc', 'BigMod')
for i in range(FILES):
    d = os.path.join(src, f'folder{i % FOLDERS:02d}')
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f'file{i:04d}.xml'), 'w') as fh:
        fh.write('<x/>' * (i % 7 + 1))

NOISE = {'USER', 'PASS', 'FEAT', 'OPTS', 'PWD', 'QUIT', 'TYPE_LOGIN'}


def measure(label, fn):
    counts.clear()
    t0 = time.time()
    fn()
    dt = time.time() - t0
    login = sum(counts[k] for k in ('USER', 'PASS', 'FEAT', 'PWD', 'QUIT'))
    total = sum(counts.values()) - login
    detail = ', '.join(f'{k} {v}' for k, v in counts.most_common() if k not in ('USER', 'PASS', 'FEAT', 'PWD', 'QUIT'))
    took = f'{dt:6.1f}s  ' if LATENCY else ''
    print(f'{label:34} {took}{total:5} commands = {total / FILES:5.2f} per file   [{detail}]', flush=True)
    return total


def up(**k):
    return core.Uploader(lambda: core.make_remote(S), core.Reporter(), retry_delay=0.1, workers=4,
                         on_conflict=lambda c: ('overwrite', True), **k)


print(f"{'LIST-only' if LIST_ONLY else 'MLSD'} server, {FILES} files in {FOLDERS} folders")
measure('upload, new folders (ask mode)', lambda: up(conflict_mode='ask').run([src], '/'))
measure('upload again (ask mode)', lambda: up(conflict_mode='ask').run([src], '/'))
measure('upload again (overwrite mode)', lambda: up(conflict_mode='overwrite').run([src], '/'))
measure('sync, nothing changed', lambda: up(sync=True).run([src], '/'))
dl = os.path.join(D, 'dl')
measure('download folder', lambda: core.Downloader(lambda: core.make_remote(S), core.Reporter(), workers=4)
        .run([('/BigMod', True, 0, None)], dl))


def preview():
    r = core.make_remote(S)
    r.connect()
    try:
        sy.preview(src, r, '/BigMod', 'up')
    finally:
        r.close()


measure('sync preview, nothing changed', preview)


def delete():
    r = core.make_remote(S)
    r.connect()
    try:
        core.delete_tree(r, '/BigMod')
    finally:
        r.close()


measure('delete folder', delete)
srv.close_all()
shutil.rmtree(D, ignore_errors=True)
