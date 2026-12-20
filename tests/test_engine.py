"""End-to-end engine tests against local servers (see tests/README). Run:
    python tests/test_engine.py 127.0.0.1 mdtest mdpass123 [sftp_port ftp_port ftps_port] [ssh_key]"""
import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mod_core as core  # noqa: E402

HOST, USER, PW = sys.argv[1:4]
PORTS = dict(SFTP=int(sys.argv[4]) if len(sys.argv) > 4 else 2222,
             FTP=int(sys.argv[5]) if len(sys.argv) > 5 else 2121,
             FTPS=int(sys.argv[6]) if len(sys.argv) > 6 else 2990)
KEY = sys.argv[7] if len(sys.argv) > 7 else ''
TMP = tempfile.mkdtemp(prefix='maddrop_test_')
core.TRUST.path = os.path.join(TMP, 'known.json')
results = []


def check(name, ok, extra=''):
    results.append((name, bool(ok)))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


def settings(proto, **kw):
    return core.ConnectionSettings(proto, HOST, PORTS[proto], USER, PW, timeout=15, **kw)


def md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as fh:
        for b in iter(lambda: fh.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


class Rep(core.Reporter):
    def __init__(self):
        self.lines = []

    def log(self, m):
        self.lines.append(m)


# ------------------------------------------------------------------ trust on first use
for proto, kind in (('SFTP', 'sftp'), ('FTPS', 'ftps')):
    r = core.make_remote(settings(proto))
    try:
        r.connect()
        check(f'{proto}: unknown identity is refused', False)
    except core.TrustError as te:
        check(f'{proto}: unknown identity is refused', not te.changed, te.fingerprint[:24])
        good = te
    r = core.make_remote(settings(proto))
    core.TRUST.accept(kind, HOST, PORTS[proto], 'SHA256:not-the-real-key')
    try:
        r.connect()
        check(f'{proto}: changed identity is refused', False)
    except core.TrustError as te:
        check(f'{proto}: changed identity is refused', te.changed and te.old == 'SHA256:not-the-real-key')
    core.TRUST.accept(kind, HOST, PORTS[proto], good.fingerprint, good.key_type)
    r = core.make_remote(settings(proto))
    r.connect()
    check(f'{proto}: trusted identity connects', r.connected, good.detail or good.key_type)
    r.close()
    ok, msg = core.test_connection(settings(proto))
    check(f'{proto}: test_connection', ok, msg[:60])

# ------------------------------------------------------------------ round trip per protocol
src = os.path.join(TMP, 'src')
os.makedirs(os.path.join(src, 'Mod', 'Config'))
for i in range(25):
    with open(os.path.join(src, 'Mod', 'Config', f'f{i}.xml'), 'wb') as fh:
        fh.write(os.urandom(1000 + i * 3000))
for proto in ('SFTP', 'FTP', 'FTPS'):
    s = settings(proto)
    probe = core.make_remote(s)
    probe.connect()
    base = core.rjoin(probe.pwd(), f'mdt_{proto}')
    core.delete_tree(probe, base) if probe.is_dir(base) else None
    probe.close()
    rep = Rep()
    up = core.Uploader(lambda s=s: core.make_remote(s), rep, retry_delay=0.2, workers=8)
    r1 = up.run([os.path.join(src, 'Mod')], base)
    dst = os.path.join(TMP, 'dst_' + proto)
    os.makedirs(dst)
    dl = core.Downloader(lambda s=s: core.make_remote(s), rep, retry_delay=0.2, workers=8)
    r2 = dl.run([(core.rjoin(base, 'Mod'), True, 0)], dst)
    # report a failed or missing file with the reason, instead of crashing on it
    names = os.listdir(os.path.join(src, 'Mod', 'Config'))
    missing = [f for f in names if not os.path.isfile(os.path.join(dst, 'Mod', 'Config', f))]
    same = not r1.failed and not r2.failed and not missing and all(
        md5(os.path.join(src, 'Mod', 'Config', f)) == md5(os.path.join(dst, 'Mod', 'Config', f)) for f in names)
    extra = '' if same else f'  failed: {(r1.failed + r2.failed)[:3]}  missing: {missing[:5]}'
    check(f'{proto}: 8-connection upload+download identical', same, f'{r1.summary()} / {r2.summary()}{extra}')
    # permissions
    r = core.make_remote(s)
    r.connect()
    target = core.rjoin(base, 'Mod', 'Config', 'f1.xml')
    try:
        r.chmod(target, 0o640)
        ent = {e.name: e for e in r.listdir(core.rjoin(base, 'Mod', 'Config'))}['f1.xml']
        check(f'{proto}: chmod 640 shows in listing', ent.mode == 0o640, oct(ent.mode or 0))
    except Exception as e:
        check(f'{proto}: chmod 640 shows in listing', False, repr(e))
    r.close()

# ------------------------------------------------------------------ big file: parallel ranges
big = os.path.join(TMP, 'big.bin')
with open(big, 'wb') as fh:
    for _ in range(40):
        fh.write(os.urandom(1 << 20))
want = md5(big)
for proto in ('SFTP', 'FTP', 'FTPS'):
    s = settings(proto)
    r = core.make_remote(s)
    r.connect()
    remote_big = core.rjoin(r.pwd(), f'mdt_{proto}', 'big.bin')
    r.upload(big, remote_big, lambda n: None)
    r.close()
    rep = Rep()
    out = os.path.join(TMP, f'big_{proto}')
    os.makedirs(out)
    t0 = time.time()
    dl = core.Downloader(lambda s=s: core.make_remote(s), rep, retry_delay=0.2, workers=4)
    res = dl.run([(remote_big, False, 40 << 20)], out)
    took = time.time() - t0
    seg = any('parts at once' in m for m in rep.lines)
    check(f'{proto}: 40 MB download in parallel parts, identical', seg and not res.failed and
          md5(os.path.join(out, 'big.bin')) == want, f'{took:.1f}s')

# ------------------------------------------------------------------ speed limit + pause
s = settings('SFTP')
core.DOWN_LIMIT.set_rate(2 << 20)
out = os.path.join(TMP, 'lim')
os.makedirs(out)
t0 = time.time()
r = core.make_remote(s)
r.connect()
r.download(core.rjoin(r.pwd(), 'mdt_SFTP', 'big.bin'), os.path.join(out, 'b'), lambda n: None)
took = time.time() - t0
core.DOWN_LIMIT.set_rate(0)
check('Speed limit 2 MB/s holds a 40 MB download to ~20 s', 17 <= took <= 26, f'{took:.1f}s')

ctl = core.Control()
got = [0]
done = threading.Event()


def run():
    core.UP_LIMIT.set_rate(4 << 20)
    try:
        r.upload(big, core.rjoin(r.pwd(), 'mdt_SFTP', 'big2.bin'), lambda n: got.__setitem__(0, got[0] + n), ctl)
    finally:
        core.UP_LIMIT.set_rate(0)
        done.set()


threading.Thread(target=run, daemon=True).start()
time.sleep(1.0)
ctl.pause()
time.sleep(0.5)
a = got[0]
time.sleep(1.5)
b = got[0]
ctl.resume()
done.wait(60)
check('Pause stops the transfer, resume finishes it', a == b and a > 0 and got[0] == 40 << 20,
      f'paused at {a >> 20} MB')
r.close()

# ------------------------------------------------------------------ SSH key login
if KEY:
    s = core.ConnectionSettings('SFTP', HOST, PORTS['SFTP'], USER, '', timeout=15, key_file=KEY)
    r = core.make_remote(s)
    try:
        r.connect()
        check('SFTP: login with SSH key, no password', r.connected)
        r.close()
    except Exception as e:
        check('SFTP: login with SSH key, no password', False, repr(e))
    s = core.ConnectionSettings('SFTP', HOST, PORTS['SFTP'], USER, '', timeout=15, key_file=KEY + '.missing')
    try:
        core.make_remote(s).connect()
        check('SFTP: missing key file gives a plain message', False)
    except core.FriendlyError as e:
        check('SFTP: missing key file gives a plain message', 'not found' in str(e), str(e)[:50])

# cleanup
for proto in ('SFTP', 'FTP', 'FTPS'):
    try:
        r = core.make_remote(settings(proto))
        r.connect()
        core.delete_tree(r, core.rjoin(r.pwd(), f'mdt_{proto}'))
        r.close()
    except Exception as e:
        print(f'(cleanup {proto}: {e})')
shutil.rmtree(TMP, ignore_errors=True)
bad = [n for n, ok in results if not ok]
print(f'\n{len(results) - len(bad)}/{len(results)} passed')
sys.exit(1 if bad else 0)
