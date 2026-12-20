"""A relay that puts a real-looking network delay between an FTP client and a local FTP server,
for speed tests (no root needed, unlike netem).

Every chunk of bytes, in both directions, arrives RTT/2 after it was sent - independently of the
chunks around it, as on a real network, so commands sent back-to-back share their round trips.
Passive data connections are relayed the same way (227 replies are rewritten to point at the
relay), and connecting a socket costs one RTT, as a TCP handshake does.

    proxy = LatencyProxy(('127.0.0.1', server_port), rtt=0.04)   # then connect to proxy.port
"""
import collections
import re
import socket
import threading
import time

_connect = socket.create_connection       # the relay's own connections take no extra time
_PASV = re.compile(rb'^227 .*?\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)')


class _Pipe:
    """One direction: bytes read now are written RTT/2 later, in order."""

    def __init__(self, src, dst, delay, rewrite=None):
        self.src, self.dst, self.delay, self.rewrite = src, dst, delay, rewrite
        self.q = collections.deque()
        self.cv = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._write, daemon=True).start()

    def _read(self):
        buf = b''
        while True:
            try:
                data = self.src.recv(65536)
            except OSError:
                data = b''
            if data and self.rewrite is not None:
                buf += data
                if b'\n' not in buf:
                    continue
                data, _, buf = buf.rpartition(b'\n')
                data = b''.join(self.rewrite(ln) for ln in (data + b'\n').splitlines(keepends=True))
            with self.cv:
                self.q.append((time.monotonic() + self.delay, data))
                self.cv.notify()
            if not data:
                return

    def _write(self):
        while True:
            with self.cv:
                while not self.q:
                    self.cv.wait()
                due, data = self.q.popleft()
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                if not data:
                    self.dst.shutdown(socket.SHUT_WR)
                    return
                self.dst.sendall(data)
            except OSError:
                return


class LatencyProxy:
    def __init__(self, target, rtt):
        self.target, self.rtt = target, rtt
        self.lsock = socket.socket()
        self.lsock.bind(('127.0.0.1', 0))
        self.lsock.listen(128)
        self.port = self.lsock.getsockname()[1]
        threading.Thread(target=self._accept, args=(self.lsock, target, True), daemon=True).start()

    def _accept(self, lsock, target, control, once=False):
        while True:
            try:
                c, _ = lsock.accept()
            except OSError:
                return
            s = _connect(target)
            for sk in (c, s):
                sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _Pipe(c, s, self.rtt / 2)
            _Pipe(s, c, self.rtt / 2, self._rewrite_pasv if control else None)
            if once:
                lsock.close()
                return

    def _rewrite_pasv(self, line):
        m = _PASV.match(line)
        if not m:
            return line
        h = '.'.join(x.decode() for x in m.groups()[:4])
        port = int(m.group(5)) * 256 + int(m.group(6))
        ls = socket.socket()
        ls.bind(('127.0.0.1', 0))
        ls.listen(1)
        threading.Thread(target=self._accept, args=(ls, (h, port), False, True), daemon=True).start()
        p = ls.getsockname()[1]
        return b'227 Entering Passive Mode (127,0,0,1,%d,%d).\r\n' % (p >> 8, p & 255)


def slow_connects(rtt):
    """Make socket.create_connection cost one RTT (the TCP handshake), as on a real network."""
    real = socket.create_connection

    def create_connection(*a, **k):
        time.sleep(rtt)
        return _connect(*a, **k)
    socket.create_connection = create_connection
    return real
