"""Many-small-files stress test for the window (Linux + Xvfb). Starts its own local FTP server,
uploads N tiny files (default 11000) through the real App and checks that the window keeps
handling events: the longest stall between two event-loop turns must stay short.

    xvfb-run python tests/gui_stress.py [N] [--skip]

--skip uploads everything once, then again in Sync mode, so nearly every file is skipped
(skips are the fastest events, so the hardest case for the window)."""
import os
import sys
import tempfile
import multiprocessing
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pyftpdlib.authorizers import DummyAuthorizer   # noqa: E402
from pyftpdlib.handlers import FTPHandler           # noqa: E402
from pyftpdlib.servers import ThreadedFTPServer     # noqa: E402

import moddrop_gui as g                             # noqa: E402

N = int(next((a for a in sys.argv[1:] if a.isdigit()), 11000))
SKIP = '--skip' in sys.argv
MAX_STALL = 0.5   # seconds the window may go without handling events

D = tempfile.mkdtemp(prefix='maddrop_stress_')
root = os.path.join(D, 'ftproot')
os.makedirs(root)
auth = DummyAuthorizer()
auth.add_user('mdtest', 'mdpass123', root, perm='elradfmwMT')
handler = type('H', (FTPHandler,), {})
handler.authorizer = auth
handler.passive_ports = range(31000, 31400)
srv = ThreadedFTPServer(('127.0.0.1', 0), handler)
srv.max_cons = 64
port = srv.socket.getsockname()[1]
# the server gets its own process, so its threads don't compete with the app for the GIL
server_proc = multiprocessing.Process(target=srv.serve_forever, daemon=True)
server_proc.start()
srv.socket.close()

# N small files: a few big folders (the worst case: one folder yields thousands at once) + nesting
src = os.path.join(D, 'pc', 'BigMod')
for i in range(N):
    sub = os.path.join(src, f'part{i % 4}', f'd{(i // 4) % 3}')
    if not os.path.isdir(sub):
        os.makedirs(sub)
    with open(os.path.join(sub, f'file{i:05d}.xml'), 'w') as fh:
        fh.write('<x/>')

app = g.App(Path(D) / 'profiles.json')
app.choose = lambda *a, **k: True
app.ask_conflict = lambda c: ('overwrite', True)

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


def idle():
    return not app.cur.transfers.active and not app.cur.job_queue


app.v_proto.set('FTP')
app.v_host.set('127.0.0.1'); app.v_port.set(str(port)); app.v_user.set('mdtest'); app.v_pass.set('mdpass123')
app.connect()
assert wait(lambda: app.connected, 20), 'connect failed'
pump(0.5)

ok = True


def run(label, sync):
    global ok
    app.v_sync.set(sync)
    stalls.clear()
    last[0] = time.perf_counter()
    app.after(10, beat)
    t0 = time.time()
    ended = []
    tp = app.cur.transfers
    orig_end = tp.end
    tp.end = lambda *a, **k: (ended.append(1), orig_end(*a, **k))
    app.start_upload([src], '/')
    finished = wait(lambda: ended and idle(), 1800)
    del tp.end
    dt = time.time() - t0
    worst = max(stalls) if stalls else 0
    stats = app.cur.transfers.stats.cget('text')
    print(f'{label}: {N} files in {dt:.1f}s, worst stall {worst * 1000:.0f} ms, '
          f'{sum(s > 0.25 for s in stalls)} stalls > 250 ms  |  {stats}', flush=True)
    if not finished:
        print(f'FAIL {label}: did not finish', flush=True)
        ok = False
    elif worst > MAX_STALL:
        print(f'FAIL {label}: window stalled {worst:.2f}s (limit {MAX_STALL}s)', flush=True)
        ok = False
    else:
        print(f'PASS {label}', flush=True)


run('upload', False)
n_up = sum(len(f) for _, _, f in os.walk(os.path.join(root, 'BigMod')))
if n_up != N:
    print(f'FAIL only {n_up} of {N} files reached the server', flush=True)
    ok = False
if SKIP:
    run('sync (all skipped)', True)
app.destroy()
server_proc.terminate()
sys.exit(0 if ok else 1)
