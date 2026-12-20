"""Upload speed against a local FTP server behind a relay that adds a real-looking network delay
(tests/latency_proxy.py: every packet takes RTT/2 each way, connecting costs a round trip).
No outside servers needed.

    python tests/ftp_speed.py [--rtt MS] [--files N] [--workers 3,6,10] [--big MB]

Prints the time for N small files (the mod-folder case) at each connection count, and for one
big file."""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pyftpdlib.authorizers import DummyAuthorizer   # noqa: E402
from pyftpdlib.handlers import FTPHandler           # noqa: E402
from pyftpdlib.servers import ThreadedFTPServer     # noqa: E402

import mod_core as core                             # noqa: E402
from latency_proxy import LatencyProxy, slow_connects   # noqa: E402


def arg(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


RTT = float(arg('--rtt', '40')) / 1000
FILES = int(arg('--files', '300'))
WORKERS = [int(x) for x in arg('--workers', '3,6,10').split(',')]
BIG_MB = int(arg('--big', '40'))

D = tempfile.mkdtemp(prefix='maddrop_speed_')
ROOT = os.path.join(D, 'ftproot')
os.makedirs(ROOT)
auth = DummyAuthorizer()
auth.add_user('u', 'p', ROOT, perm='elradfmwMT')
handler = type('H', (FTPHandler,), {'authorizer': auth, 'passive_ports': range(35000, 37000)})
srv = ThreadedFTPServer(('127.0.0.1', 0), handler)
srv.max_cons = 64
threading.Thread(target=srv.serve_forever, daemon=True).start()
proxy = LatencyProxy(('127.0.0.1', srv.socket.getsockname()[1]), RTT)
slow_connects(RTT)
S = core.ConnectionSettings('FTP', '127.0.0.1', proxy.port, 'u', 'p')

src = os.path.join(D, 'pc', 'Mod')
for i in range(FILES):
    d = os.path.join(src, f'folder{i % 15:02d}')
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f'file{i:04d}.xml'), 'wb') as fh:
        fh.write(os.urandom(2000 + (i * 37) % 8000))
big = os.path.join(D, 'pc', 'big.bin')
with open(big, 'wb') as fh:
    fh.write(os.urandom(BIG_MB << 20))

print(f'RTT {RTT * 1000:.0f} ms, {FILES} small files in 15 folders', flush=True)
for w in WORKERS:
    t0 = time.time()
    res = core.Uploader(lambda: core.make_remote(S), core.Reporter(), workers=w).run([src], f'/w{w}')
    dt = time.time() - t0
    rt = dt / FILES * w / RTT
    print(f'  {w:2} connections: {dt:6.1f} s  ({FILES / dt:5.1f} files/s, about {rt:.1f} round trips per file '
          f'per connection)  {"OK" if not res.failed else res.failed[:2]}', flush=True)
    ok = all(os.path.getsize(os.path.join(ROOT, f'w{w}', 'Mod', f'folder{i % 15:02d}', f'file{i:04d}.xml'))
             == 2000 + (i * 37) % 8000 for i in range(FILES))
    if not ok:
        print('  FILES DIFFER ON THE SERVER', flush=True)
t0 = time.time()
res = core.Uploader(lambda: core.make_remote(S), core.Reporter(), workers=3).run([big], '/big')
dt = time.time() - t0
print(f'  one {BIG_MB} MB file: {dt:5.1f} s ({BIG_MB / dt:5.1f} MB/s)', flush=True)
srv.close_all()
shutil.rmtree(D, ignore_errors=True)
