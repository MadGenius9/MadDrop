"""
MadDrop core - everything except the window.

* FTP, FTPS (explicit TLS) and SFTP remotes (ftplib / paramiko)
* Server identity checks: SFTP host keys and FTPS certificates are remembered on first use
  and a change is reported loudly (TrustError)
* Speed limits, pause/resume, parallel big-file downloads
* Transfer engine: recursive upload, sync (skip unchanged), delete-extra,
  cancel, retry, download/delete helpers
* ModInfo.xml check for 7 Days to Die mods
* Connection profiles saved next to the app

No GUI code lives here, so it can be tested headlessly (see tests/).
"""
from __future__ import annotations

import base64
import calendar
import dataclasses
import codecs
import errno
import hashlib
import collections
import ftplib
import json
import os
import posixpath
import queue
import re
import select
import socket
import ssl
import stat as stat_mod
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

try:
    import paramiko
except Exception:
    paramiko = None

APP_NAME = 'MadDrop'
APP_VERSION = '3.2.3'
DEFAULT_PORTS = {'SFTP': 22, 'FTP': 21, 'FTPS': 21}
PROTOCOLS = ['SFTP', 'FTP', 'FTPS']
CHUNK = 262144
SFTP_RESUME_BACK = 524288
SAFE_SUFFIX = '.maddrop-part'   # temporary upload name with "safe overwrite" (.<name>.maddrop-part)
SAFE_OLD_SUFFIX = '.maddrop-old'  # the old file, set aside while the new one is moved in
RESUME_CHECK = 65536   # bytes compared before continuing a file the server already has part of
IGNORED_NAMES = {'thumbs.db', 'desktop.ini', '.ds_store'}
JUNK_NAMES = {'thumbs.db', 'desktop.ini', '.ds_store', '.git', '.svn', '__pycache__',
              '.vs'}
DEFAULT_WORKERS = 3
MAX_WORKERS = 10
# SFTP flow control: a bigger window keeps more data in flight on long-distance links
SFTP_WINDOW = 1 << 25
SFTP_MAX_PACKET = 32768
# parallel ranges for one big download when other connections are idle
SEGMENT_MIN = 32 * 1024 * 1024
SEGMENTS_MAX = 4
# uploads: files this big get a connection of their own while the others send the small ones
BIG_FILE = 4 * 1024 * 1024
KNOWN_HOSTS_FILE_NAME = 'maddrop_known_hosts.json'
MTIME_TOLERANCE = 2


# ----------------------------------------------------------------------------------- errors
class CancelledError(Exception):
    """Raised inside a transfer when the user pressed Cancel."""


class FriendlyError(Exception):
    """An error whose text is already written for a non-programmer."""


class TrustError(Exception):
    """The server's identity (SFTP host key / FTPS certificate) is new or has CHANGED.
    The window asks the user, calls TRUST.accept(...) and connects again."""

    def __init__(self, kind: str, host: str, port: int, fingerprint: str, key_type: str = '',
                 old: Optional[str] = None, detail: str = ''):
        self.kind, self.host, self.port = kind, host, int(port)
        self.fingerprint, self.key_type, self.old, self.detail = fingerprint, key_type, old, detail
        self.changed = old is not None
        what = 'host key' if kind == 'sftp' else 'certificate'
        if self.changed:
            msg = (f'WARNING: the {what} of {host}:{port} has CHANGED since you last connected. This can mean '
                   f'someone is intercepting the connection - or that the host reinstalled the server. '
                   f'Connect from the Connect window to review it.')
        else:
            msg = (f'MadDrop has not seen this server\'s {what} before. Connect to {host}:{port} from the '
                   f'Connect window once to check and trust it.')
        super().__init__(msg)


class TrustStore:
    """Remembered server identities (like ssh's known_hosts), saved in data_dir() as JSON:
    {"sftp|host|port": {"fp": "SHA256:...", "type": "ssh-ed25519", "added": 1731700000}, ...}"""

    def __init__(self, path: Optional[Path] = None):
        self.path = path
        self._data = None
        self._lock = threading.Lock()

    def _file(self) -> Path:
        return Path(self.path) if self.path else data_dir() / KNOWN_HOSTS_FILE_NAME

    def _load(self) -> dict:
        if self._data is None:
            try:
                with open(self._file(), encoding='utf-8') as fh:
                    self._data = json.load(fh)
                if not isinstance(self._data, dict):
                    self._data = {}
            except (OSError, ValueError):
                self._data = {}
        return self._data

    @staticmethod
    def _key(kind: str, host: str, port: int) -> str:
        return f'{kind}|{host.strip().lower()}|{int(port)}'

    def get(self, kind: str, host: str, port: int) -> Optional[dict]:
        with self._lock:
            return self._load().get(self._key(kind, host, port))

    def accept(self, kind: str, host: str, port: int, fingerprint: str, key_type: str = ''):
        with self._lock:
            d = self._load()
            d[self._key(kind, host, port)] = {'fp': fingerprint, 'type': key_type, 'added': int(time.time())}
            try:
                f = self._file()
                tmp = str(f) + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(d, fh, indent=1, sort_keys=True)
                os.replace(tmp, f)
            except OSError:
                pass

    def forget(self, kind: str, host: str, port: int):
        with self._lock:
            self._load().pop(self._key(kind, host, port), None)

    def check(self, kind: str, host: str, port: int, fingerprint: str, key_type: str = '', detail: str = ''):
        known = self.get(kind, host, port)
        if known is None:
            raise TrustError(kind, host, port, fingerprint, key_type, None, detail)
        if known.get('fp') != fingerprint:
            raise TrustError(kind, host, port, fingerprint, key_type, known.get('fp', '?'), detail)


TRUST = TrustStore()


def ssh_fingerprint(key) -> str:
    """OpenSSH style: SHA256:base64 (what `ssh-keygen -lf` prints)."""
    return 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')


def cert_fingerprint(der: bytes) -> str:
    h = hashlib.sha256(der).hexdigest().upper()
    return ':'.join(h[i:i + 2] for i in range(0, len(h), 2))


def cert_details(der: bytes) -> str:
    """'issued to X by Y, valid until 2027-01-01' - best effort."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        c = x509.load_der_x509_certificate(der)

        def cn(name):
            v = name.get_attributes_for_oid(NameOID.COMMON_NAME)
            return v[0].value if v else name.rfc4514_string()
        until = getattr(c, 'not_valid_after_utc', None) or c.not_valid_after
        self_signed = c.issuer == c.subject
        return (f'Issued to {cn(c.subject)} by {cn(c.issuer)}' + (' (self-signed)' if self_signed else '')
                + f', valid until {until:%Y-%m-%d}')
    except Exception:
        return ''


# ----------------------------------------------------------------- speed limit + pause
class Throttle:
    """A shared speed limit (token bucket). rate = bytes per second, 0 = unlimited."""

    def __init__(self):
        self.rate = 0
        self._lock = threading.Lock()
        self._allow = 0.0
        self._t = time.monotonic()

    def set_rate(self, bytes_per_second: int):
        with self._lock:
            self.rate = max(0, int(bytes_per_second or 0))
            self._allow = 0.0
            self._t = time.monotonic()

    def take(self, n: int, cancel=None):
        if self.rate <= 0 or n <= 0:
            return
        while True:
            with self._lock:
                rate = self.rate
                if rate <= 0:
                    return
                now = time.monotonic()
                self._allow = min(float(rate), self._allow + (now - self._t) * rate)
                self._t = now
                if self._allow >= n or self._allow >= rate:
                    self._allow -= n
                    return
                need = (min(n, rate) - self._allow) / rate
            time.sleep(min(0.25, max(0.005, need)))
            if cancel is not None and cancel.is_set():
                raise CancelledError()


UP_LIMIT = Throttle()
DOWN_LIMIT = Throttle()


class Control(threading.Event):
    """A tab's cancel flag (set = cancel) that can also pause: transfers wait at the next block."""

    def __init__(self):
        super().__init__()
        self._run = threading.Event()
        self._run.set()

    @property
    def paused(self) -> bool:
        return not self._run.is_set()

    def pause(self):
        self._run.clear()

    def resume(self):
        self._run.set()

    def set(self):
        super().set()
        self._run.set()

    def wait_while_paused(self):
        while not self._run.wait(0.2):
            if self.is_set():
                break


def friendly_error(exc: BaseException, host: str = '', port: int = 0, protocol: str = '') -> str:
    """Turn any exception into a short, plain-language explanation."""
    where = f'{host}:{port}' if host else 'the server'
    if isinstance(exc, FriendlyError):
        return str(exc)
    if isinstance(exc, CancelledError):
        return 'Cancelled.'
    if isinstance(exc, TrustError):
        return str(exc)
    if paramiko is not None and isinstance(exc, paramiko.AuthenticationException):
        return ('Login failed: the username or password was not accepted. Check them for typos '
                '(copy/paste can add a trailing space).')
    if isinstance(exc, ftplib.error_perm):
        text = str(exc)
        if text.startswith('530') or ('login' in text.lower() and 'incorrect' in text.lower()):
            return ('Login failed: the username or password was not accepted. Check them for typos '
                    '(copy/paste can add a trailing space).')
        if isinstance(exc, FtpOpError):
            return exc.describe()
        return f'The server refused that action (permission denied or not found): {text}'
    if isinstance(exc, socket.gaierror):
        return f"Could not find the server '{host}'. Check the host/address for typos and that you are online."
    if isinstance(exc, ConnectionRefusedError):
        return (f'Connection refused by {where}. The port or protocol is probably wrong '
                f'(is it FTP or SFTP?), or the server is switched off.')
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return (f'Timed out talking to {where}. Check the host and port, that the server is running, '
                f'and that a firewall/antivirus is not blocking it.')
    if isinstance(exc, ssl.SSLError):
        return f'Secure (TLS) connection failed: {exc}. Try plain FTP or SFTP if your host does not support FTPS.'
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, EOFError)):
        return (f'{where} closed the connection unexpectedly. If this happens right away, the protocol '
                f"or port is probably wrong (you chose {protocol or 'a protocol'}).")
    if paramiko is not None and isinstance(exc, paramiko.ssh_exception.NoValidConnectionsError):
        return f'Connection refused by {where}. The port or protocol is probably wrong, or the server is switched off.'
    if paramiko is not None and isinstance(exc, paramiko.SSHException):
        text = str(exc)
        if 'banner' in text.lower():
            return f'{where} did not answer like an SFTP server. Try FTP instead, or check the port.'
        return f'SFTP/SSH problem: {text}'
    if isinstance(exc, PermissionError):
        return f'Permission denied: {exc}'
    if isinstance(exc, FileNotFoundError):
        return f'File or folder not found: {exc}'
    if isinstance(exc, OSError):
        return f'Network/file error: {exc}'
    return f'{type(exc).__name__}: {exc}'


def is_fatal_connect_error(exc: BaseException) -> bool:
    """Errors where retrying cannot possibly help."""
    if isinstance(exc, (TrustError, FriendlyError)):
        return True
    if paramiko is not None and isinstance(exc, paramiko.AuthenticationException):
        return True
    if isinstance(exc, ftplib.error_perm) and str(exc).startswith('530'):
        return True
    if isinstance(exc, socket.gaierror):
        return True
    return False


def is_retryable(exc: BaseException, connected_before: bool) -> bool:
    if isinstance(exc, (CancelledError, FriendlyError, KeyboardInterrupt)):
        return False
    if is_fatal_connect_error(exc):
        return False
    if isinstance(exc, ftplib.error_perm):
        return False
    if isinstance(exc, ConnectionRefusedError):
        return connected_before
    if isinstance(exc, (PermissionError, FileNotFoundError, IsADirectoryError, NotADirectoryError,
                        FileExistsError)):
        return False
    if isinstance(exc, (OSError, EOFError, ftplib.error_temp, ftplib.error_reply, ftplib.error_proto,
                        ssl.SSLError)):
        return True
    if paramiko is not None and isinstance(exc, paramiko.SSHException):
        return True
    return False


# ------------------------------------------------------------------------------------ paths
def norm_remote(path: str) -> str:
    """Normalise a remote path to an absolute POSIX path ('/a/b')."""
    p = (path or '/').replace('\\', '/').strip()
    if not p.startswith('/'):
        p = '/' + p
    p = posixpath.normpath(p)
    return '/' if p in ('.', '//') else p


def rjoin(base: str, *parts: str) -> str:
    return norm_remote(posixpath.join(base, *parts))


def human_size(n: Optional[float]) -> str:
    if n is None:
        return ''
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{int(n)} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024
    return ''


def fmt_time(ts: Optional[int]) -> str:
    if ts is None:
        return ''
    try:
        return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')
    except (OverflowError, OSError, ValueError):
        return ''


def parse_host_input(text: str) -> Tuple[str, Optional[int], Optional[str]]:
    """
    Accept what people paste from a hosting panel:
      '167.114.172.201:8821', 'sftp://host:2022', 'ftp://user@host', 'host'
    Returns (host, port or None, protocol or None).
    """
    t = text.strip()
    proto = None
    m = re.match(r'^(sftp|ftps|ftp)://', t, re.I)
    if m:
        proto = m.group(1).upper()
        t = t[m.end():]
    t = t.split('/', 1)[0]
    if '@' in t:
        t = t.rsplit('@', 1)[1]
    port = None
    m = re.match(r'^(.*):(\d{1,5})$', t)
    if m and not t.count(':') > 1:
        t, port = m.group(1), int(m.group(2))
    return t.strip(), port, proto


@dataclass
class RemoteEntry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: Optional[int] = None
    mode: Optional[int] = None


def perms_to_mode(text: str) -> Optional[int]:
    """'rwxr-xr-x' -> 0o755 (also accepts setuid/sticky letters)."""
    if len(text) < 9:
        return None
    mode = 0
    for i, ch in enumerate(text[:9]):
        bit = 1 << (8 - i)
        if ch in 'rwxsStT' and not (ch in 'ST'):
            mode |= bit
    return mode


def mode_to_perms(mode: int) -> str:
    return ''.join(c if mode & (1 << (8 - i)) else '-' for i, c in enumerate('rwxrwxrwx'))


def _parse_ftp_time(value: str) -> Optional[int]:
    """'20261113125030' or '20261113125030.123' (UTC) -> epoch seconds."""
    try:
        value = value.strip().split('.')[0]
        dt = datetime.strptime(value[:14], '%Y%m%d%H%M%S')
        return calendar.timegm(dt.timetuple())
    except (ValueError, IndexError):
        return None


_UNIX_LIST = re.compile(
    r'^([\-dlcbps])[rwxsStT\-]{9}[+@.]?\s+\d+\s+(?:\S+\s+){1,2}?(\d+)\s+(?:[A-Za-z]{3}\s+\d{1,2}\s+(?:\d{4}|\d{1,2}:\d{2})|\d{4}-\d\d-\d\d\s+\d{1,2}:\d\d(?::\d\d(?:\.\d+)?)?(?:\s+[+-]\d{4})?)\s+(.+)$')
_DOS_LIST = re.compile(
    r'^(\d{1,4}[-/]\d{1,2}[-/]\d{1,4})\s+(\d{1,2}:\d{2}(?::\d{2})?\s?(?:AM|PM)?)\s+(<DIR>|<JUNCTION>|\d+)\s+(.+)$', re.I)


def parse_list_line(line: str) -> Optional[RemoteEntry]:
    """Parse one line of a classic FTP LIST (unix or DOS style)."""
    line = line.rstrip('\r\n')
    m = _UNIX_LIST.match(line)
    if m:
        kind, size, name = m.group(1), int(m.group(2)), m.group(3)
        if kind == 'l' and ' -> ' in name:
            name = name.split(' -> ', 1)[0]
        if name in ('.', '..'):
            return None
        return RemoteEntry(name, kind in ('d', 'l'), 0 if kind in ('d', 'l') else size, None,
                           perms_to_mode(line[1:10]))
    m = _DOS_LIST.match(line)
    if m:
        name = m.group(4)
        if name in ('.', '..'):
            return None
        is_dir = m.group(3).startswith('<')
        return RemoteEntry(name, is_dir, 0 if is_dir else int(m.group(3)), None)
    return None


# ---------------------------------------------------------------------------------- remotes
@dataclass
class ConnectionSettings:
    protocol: str = 'SFTP'
    host: str = ''
    port: int = 22
    username: str = ''
    password: str = ''
    timeout: float = 20.0
    key_file: str = ''        # SFTP: private key (OpenSSH / PEM). Its passphrase goes in `password`.
    use_agent: bool = True    # SFTP: also try keys from Pageant / the OpenSSH agent


class Remote:
    """Common interface for FTP / FTPS / SFTP. All paths are absolute POSIX paths."""
    preserves_mtime = True
    # listdir() gives exact (UTC, to the second) modified times
    listing_mtime_exact = True

    def __init__(self, settings: ConnectionSettings):
        self.s = settings
        self.connected = False
        self._dirs_known = set()
        self.log = lambda m: None

    def connect(self):
        try:
            self._login()
        except (TrustError, FriendlyError):
            raise
        except Exception:
            # the server may be full because of logins kept open for later: give them back, try again
            if not POOL.drop(self.s):
                raise
            self._login()

    def _login(self): raise NotImplementedError
    def close(self): raise NotImplementedError

    def still_alive(self, ask: bool) -> bool:
        """Can an idle connection still be used? ask=True costs one round trip."""
        raise NotImplementedError

    def park(self):
        """Get ready to wait for the next job: finish what is pending, forget what may change."""
        self._dirs_known.clear()
        self.log = lambda m: None

    def kill(self):
        """Drop the connection immediately (called from another thread on Cancel)."""
        self.connected = False
        try:
            self.close()
        except Exception:
            pass

    def pwd(self) -> str: raise NotImplementedError
    def listdir(self, path: str) -> List[RemoteEntry]: raise NotImplementedError
    def stat(self, path: str) -> Optional[RemoteEntry]: raise NotImplementedError
    def mkdir(self, path: str): raise NotImplementedError
    def remove(self, path: str): raise NotImplementedError
    def rmdir(self, path: str): raise NotImplementedError
    def rename(self, old: str, new: str): raise NotImplementedError

    def replace(self, src: str, dst: str, backup: Optional[str] = None):
        """Rename src to dst, replacing dst if it exists, without ever leaving dst's name empty
        while the old file is gone. Servers whose rename refuses an existing target (IIS
        and others): dst is first renamed aside to `backup` (never deleted), src is moved
        in, and only then is the backup removed. If moving src in fails, the backup is renamed
        back at once; if even that is impossible (the connection died), the backup is still on
        the server under its own name - Uploader puts it back on a fresh connection."""
        try:
            self.rename(src, dst)
            return
        except CancelledError:
            raise
        except Exception as first:
            err = first
        d, name = posixpath.split(dst)
        backup = backup or rjoin(d, f'.{name}{SAFE_OLD_SUFFIX}')
        try:
            self.rename(dst, backup)
        except CancelledError:
            raise
        except Exception:
            # A backup left by an earlier interrupted swap can block this rename. Only clear it
            # when dst is really there (so the backup is not the only copy), then try once more.
            try:
                if self.stat(dst) is None or self.stat(backup) is None:
                    raise err
                self.remove(backup)
                self.rename(dst, backup)
            except CancelledError:
                raise
            except Exception:
                raise err
        try:
            self.rename(src, dst)
        except BaseException:
            try:
                self.rename(backup, dst)          # undo: the old file goes back under its name
            except Exception:
                pass
            raise
        try:
            self.remove(backup)
        except Exception:
            pass
    def set_mtime(self, path: str, mtime: int): raise NotImplementedError
    def chmod(self, path: str, mode: int): raise NotImplementedError

    def download_range(self, remote: str, offset: int, length: int, write: Callable[[bytes], None],
                       cancel: Optional[threading.Event] = None):
        """Stream bytes [offset, offset+length) of a remote file into write(). Used for parallel
        big-file downloads; the connection may be left unusable afterwards (caller closes it)."""
        raise NotImplementedError

    def upload(self, local: str, remote: str, progress: Callable[[int], None],
               cancel: Optional[threading.Event] = None, resume: bool = False, allow_complete: bool = True):
        """resume=True: the server may already hold the start of this file - continue after it,
        but only once _resume_ok() agrees it really is the start of this file. allow_complete=False:
        a copy of the full size is not taken as finished (the caller cannot tell it from an old
        version of the same size) and is sent again."""
        raise NotImplementedError

    def _resume_spans(self, end: int) -> List[Tuple[int, int]]:
        """Which bytes of the first `end` to compare before resuming: the first and last 64 KB."""
        spans = [(0, min(end, RESUME_CHECK))]
        if end > RESUME_CHECK:
            spans.append((max(RESUME_CHECK, end - RESUME_CHECK), end - max(RESUME_CHECK, end - RESUME_CHECK)))
        return spans

    def _resume_ok(self, local: str, remote: str, end: int) -> bool:
        """Do the server's first `end` bytes of `remote` look like the start of `local`? Guards
        resume against an older, different file under the same name (appending to it would
        corrupt it; calling it complete would leave the old version on the server)."""
        try:
            with open(local, 'rb') as fh:
                for off, ln in self._resume_spans(end):
                    fh.seek(off)
                    if self.read_range(remote, off, ln) != fh.read(ln):
                        return False
            return True
        except CancelledError:
            raise
        except Exception as e:
            self.log(f'Resume: could not compare {remote} ({e}); sending all of it.')
            return False

    def download(self, remote: str, local: str, progress: Callable[[int], None],
                 cancel: Optional[threading.Event] = None,
                 expect: Optional[Tuple[int, Optional[int]]] = None):
        raise NotImplementedError

    def read_range(self, remote: str, offset: int, length: int) -> bytes:
        """Up to `length` bytes of a remote file starting at `offset` (used by the preview)."""
        raise NotImplementedError

    def stat_file(self, path: str):
        """stat() for a path that is most likely a file."""
        return self.stat(path)

    def is_dir(self, path: str) -> bool:
        e = self.stat(path)
        return bool(e and e.is_dir)

    def makedirs(self, path: str):
        path = norm_remote(path)
        if path == '/' or path in self._dirs_known:
            return
        if self.is_dir(path):
            self._dirs_known.add(path)
            return
        self.makedirs(posixpath.dirname(path))
        try:
            self.mkdir(path)
        except Exception:
            if not self.is_dir(path):
                raise
        self._dirs_known.add(path)

    @staticmethod
    def _check_cancel(cancel):
        if cancel is not None:
            if getattr(cancel, 'paused', False):
                cancel.wait_while_paused()
            if cancel.is_set():
                raise CancelledError()


# ---------------------------------------------------------------------- resumable downloads
def _part_offset(tmp: str, expect) -> int:
    """How many bytes of `tmp` (a '.part' file) can be kept: only when its sidecar matches the remote
    file's current (size, mtime) and it is shorter than the file."""
    try:
        have = os.path.getsize(tmp)
        with open(tmp + '.meta', 'r', encoding='utf-8') as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return 0
    if not expect or not expect[0] or have <= 0 or have >= expect[0]:
        return 0
    if meta.get('size') != expect[0] or meta.get('mtime') != expect[1]:
        return 0
    return have


def _part_meta_write(tmp: str, expect):
    if not expect:
        return
    try:
        with open(tmp + '.meta', 'w', encoding='utf-8') as fh:
            json.dump({'size': expect[0], 'mtime': expect[1]}, fh)
    except OSError:
        pass


def _part_remove(tmp: str):
    for f in (tmp, tmp + '.meta'):
        try:
            os.remove(f)
        except OSError:
            pass


# -------------------------------------------------------------------------------------- FTP
# FTP names are bytes; most servers send UTF-8, some send their own codepage (Windows-1252 ...).
# This codec is UTF-8, except that bytes which are not UTF-8 survive as placeholder characters
# (surrogateescape, as Python does for Linux file names) and are sent back as the same bytes.
# So a listing never breaks on such a name, and RETR/DELE/RNFR of it still find the file.
FTP_ENCODING = 'utf-8-maddrop'


class _SescEncoder(codecs.IncrementalEncoder):
    def __init__(self, errors='strict'):
        super().__init__('surrogateescape')

    def encode(self, input, final=False):
        return codecs.utf_8_encode(input, self.errors)[0]


class _SescDecoder(codecs.BufferedIncrementalDecoder):
    def __init__(self, errors='strict'):
        super().__init__('surrogateescape')

    _buffer_decode = staticmethod(codecs.utf_8_decode)


def _ftp_codec(name):
    if name.replace('-', '_') != 'utf_8_maddrop':
        return None
    return codecs.CodecInfo(
        name=FTP_ENCODING,
        encode=lambda s, errors='strict': codecs.utf_8_encode(s, 'surrogateescape'),
        decode=lambda b, errors='strict': codecs.utf_8_decode(b, 'surrogateescape', True),
        incrementalencoder=_SescEncoder, incrementaldecoder=_SescDecoder)


codecs.register(_ftp_codec)


def local_name(name: str) -> str:
    """The name to save a server file under on this PC. A name that was not UTF-8 on the server
    (it holds placeholder characters) is read as Windows-1252 - the usual case: 'Caf\xe9' -> 'Café'."""
    if not any('\udc80' <= ch <= '\udcff' for ch in name):
        return name
    return name.encode('utf-8', 'surrogateescape').decode('cp1252', 'replace')


class FtpOpError(ftplib.error_perm):
    """An FTP command was refused. Remembers WHICH command and path, so the message
    can say exactly what failed (str() is still the plain server reply)."""

    def __init__(self, cmd: str, path: str, reply: str, tried: str = ''):
        super().__init__(reply)
        self.cmd, self.path, self.reply, self.tried = cmd, path, reply, tried

    def describe(self) -> str:
        s = f'The server refused {self.cmd} {self.path}: {self.reply}'
        if self.tried:
            s += f' (I also tried {self.tried})'
        return s


# (host, port, user, tls) -> (FEAT reply, home folder): the 2nd, 3rd ... connection need not ask again
_SERVER_INFO: Dict[tuple, Tuple[str, str]] = {}
_EARLY_REFUSED = set()        # (host, port) of servers that want the data connection before the command


_REPLY = re.compile(r'[1-5]\d\d(?:[ -]|$)')        # how every FTP reply starts
NO_REPLY = 2.0           # after a text without a code: seconds to wait for a real reply ...
LATE_REPLY = 8.0         # ... and when the reply before it was an error


def _no_delay(sock):
    """Send small packets at once. By default TCP holds a small packet back while an earlier one is
    unconfirmed (Nagle), so a command sent right behind another waited a whole round trip."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


class _FtpLog:
    """Mixin for ftplib.FTP / FTP_TLS: sends every command and reply line to log_fn, and
    skips commands that would change nothing (TYPE / CWD / OPTS MLST to what is already set)
    - each one costs a full network round trip."""
    log_fn: Optional[Callable[[str], None]] = None
    cur_type: Optional[str] = None
    cur_dir: Optional[str] = None
    mlst_opts: Optional[str] = None
    data_sock = None

    def putline(self, line):
        fn = self.log_fn
        if fn:
            shown = 'PASS ********' if line.upper().startswith('PASS ') else line
            try:
                fn('> ' + shown)
            except Exception:
                pass
        super().putline(line)

    def getline(self):
        line = super().getline()
        fn = self.log_fn
        if fn:
            try:
                fn('< ' + line)
            except Exception:
                pass
        return line

    def getmultiline(self):
        """Some Windows game hosts send an error text without a reply code: "The system cannot find
        the file specified." It is either the rest of the error before it ("550 ..." broken over two
        lines) or the whole answer to this command. In the first case the real reply follows; in the
        second nothing does, and the text counts as a refusal (550). (Not for the welcome line:
        there it means that this is not an FTP server at all.)"""
        resp = super().getmultiline()
        while self.welcome is not None and not _REPLY.match(resp):
            text = resp
            self.sock.settimeout(min(self.timeout, LATE_REPLY if self._after_error else NO_REPLY))
            try:
                resp = super().getmultiline()
            except (socket.timeout, TimeoutError):
                # a reader that has timed out once refuses to go on: make a new one
                self.file = self.sock.makefile('r', encoding=self.encoding)
                self.no_codes = True
                resp = '550 ' + text
            finally:
                self.sock.settimeout(self.timeout)
        self._after_error = resp[:1] in ('4', '5')
        return resp

    _after_error = False      # the last reply was an error, so the rest of its text may follow
    no_codes = False          # this server has answered a command with a text without a code

    def _redundant(self, cmd: str) -> bool:
        up = cmd.upper()
        if up == 'TYPE A' and self._list_binary and self.cur_type == 'I':
            return True
        if up.startswith('TYPE '):
            return self.cur_type == up[5:].strip()
        if up.startswith('OPTS MLST'):
            return self.mlst_opts == up
        return False

    def _after_ok(self, cmd: str):
        up = cmd.upper()
        if up.startswith('TYPE '):
            self.cur_type = up[5:].strip()
        elif up.startswith('OPTS MLST'):
            self.mlst_opts = up

    # -- pipelining: a command whose answer can wait --------------------------------------------
    # Each FTP command costs a round trip to the server. A command that nothing waits on (the date
    # of the file just uploaded) is sent at once and its reply is read just before the next
    # command's reply, so the two share one round trip.
    _pending = None

    def send_later(self, cmd: str, on_error: Optional[Callable[[str, BaseException], None]] = None):
        self.putcmd(cmd)
        if self._pending is None:
            self._pending = collections.deque()
        self._pending.append((cmd, on_error))

    def drain(self):
        """Read the replies of commands sent with send_later (in order). A refusal goes to that
        command's on_error; a dead connection raises as usual."""
        while self._pending:
            cmd, on_error = self._pending.popleft()
            try:
                self.getresp()
            except (ftplib.error_reply, ftplib.error_temp, ftplib.error_perm) as e:
                if on_error is not None:
                    on_error(cmd, e)

    def sendcmd(self, cmd):
        if self._redundant(cmd):
            return '200 (already set)'
        self.putcmd(cmd)
        self.drain()
        resp = self.getresp()
        self._after_ok(cmd)
        return resp

    def voidcmd(self, cmd):
        if self._redundant(cmd):
            return '200 (already set)'
        self.putcmd(cmd)
        self.drain()
        resp = self.getresp()
        if resp[:1] != '2':
            raise ftplib.error_reply(resp)
        self._after_ok(cmd)
        return resp

    def cwd(self, dirname):
        if dirname and dirname.startswith('/') and dirname == self.cur_dir:
            return '250 (already there)'
        self.cur_dir = None
        resp = super().cwd(dirname)
        self.cur_dir = dirname if dirname.startswith('/') else None
        return resp

    # The transfer command (STOR, RETR, LIST ...) goes out while the data connection is being made,
    # instead of after: the server's "150 ready" and the TCP connect then take one round trip
    # between them, not two. A server that answers 425 to that order gets the classic order from
    # then on.
    early_cmd = True
    early_key = None          # (host, port): servers that refused this order, for every connection

    def _early_off(self):
        self.early_cmd = False
        if self.early_key is not None:
            _EARLY_REFUSED.add(self.early_key)

    def _open_data(self, cmd, rest=None):
        if not (self.passiveserver and self.early_cmd):
            return ftplib.FTP.ntransfercmd(self, cmd, rest)
        host, port = self.makepasv()
        if rest is not None:
            self.sendcmd('REST %s' % rest)
        self.putcmd(cmd)
        try:
            conn = socket.create_connection((host, port), self.timeout, source_address=self.source_address)
        except OSError:
            # the server waits for this data connection and answers the command with an error
            # when it gives up: read that, so the replies stay in step
            self._early_off()
            try:
                self.getresp()
            except Exception:
                pass
            raise
        try:
            conn = self._start_data(conn)
            resp = self.getresp()
            if resp[0] == '2':
                resp = self.getresp()
            if resp[0] != '1':
                raise ftplib.error_reply(resp)
        except ftplib.error_temp as e:
            if str(e)[:3] in ('425', '426'):
                self._early_off()
            conn.close()
            raise
        except BaseException:
            conn.close()
            raise
        size = ftplib.parse150(resp) if resp[:3] == '150' else None
        return conn, size

    def _start_data(self, conn):
        """The data connection is up, the server's reply to the command not read yet."""
        _no_delay(conn)
        return conn

    def connect(self, *a, **k):
        resp = super().connect(*a, **k)
        _no_delay(self.sock)
        return resp

    def ntransfercmd(self, cmd, rest=None):
        conn, size = self._open_data(cmd, rest)
        self.data_sock = conn
        return conn, size

    def retrlines(self, cmd, callback=None):
        """LIST / MLSD without ftplib's 'TYPE A' first: listings read fine in binary mode,
        and switching to ASCII and back to binary for the next transfer
        cost two round trips per folder."""
        self._list_binary = True
        try:
            return super().retrlines(cmd, callback)
        finally:
            self._list_binary = False

    _list_binary = False


class LoggedFTP(_FtpLog, ftplib.FTP):
    pass


class LoggedFTPTLS(_FtpLog, ftplib.FTP_TLS):
    """FTPS whose data connections resume the control connection's TLS session. Many servers
    (vsftpd require_ssl_reuse, ProFTPD) refuse data connections without it -
    plain Python ftplib does not do this, which is why some FTPS servers list nothing."""

    def _wrap_data(self, conn):
        return self.context.wrap_socket(conn, server_hostname=self.host, do_handshake_on_connect=False,
                                        session=getattr(self.sock, 'session', None))

    def _start_data(self, conn):
        """Send the TLS hello now instead of after the server's "150": servers that only say 150 once
        the data connection is there (vsftpd) would otherwise cost one more round trip."""
        conn = super()._start_data(conn)
        if self._prot_p:
            conn = self._wrap_data(conn)
            conn.settimeout(0)
            try:
                conn.do_handshake()
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                pass
            conn.settimeout(self.timeout)
        return conn

    def ntransfercmd(self, cmd, rest=None):
        conn, size = self._open_data(cmd, rest)
        if self._prot_p:
            try:
                if not isinstance(conn, ssl.SSLSocket):       # the classic order (see _open_data)
                    _no_delay(conn)
                    conn = self._wrap_data(conn)
                conn.do_handshake()
            except Exception:
                conn.close()
                raise
        self.data_sock = conn
        return conn, size

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """ftplib's, except for the end of the upload: ftplib waits for the server's TLS goodbye, then
        closes, then waits for the "226 complete". Here our goodbye and the end of the stream go out
        together and only the 226 is waited for. The socket is closed after the 226: closing it with
        unread bytes from the server (TLS session tickets) would reset it and lose the file's end."""
        if not self._prot_p:
            return super().storbinary(cmd, fp, blocksize, callback, rest)
        self.voidcmd('TYPE I')
        with self.transfercmd(cmd, rest) as conn:
            while buf := fp.read(blocksize):
                conn.sendall(buf)
                if callback:
                    callback(buf)
            conn.settimeout(0)
            while True:
                try:
                    conn.unwrap()
                except ssl.SSLWantWriteError:
                    if not select.select([], [conn], [], self.timeout)[1]:
                        raise socket.timeout('timed out')
                    continue
                except ssl.SSLWantReadError:       # our goodbye is sent; the server's is not here yet
                    pass
                break
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass          # the server closed first; its reply says whether it has the file
            return self.voidresp()


def _mtime_unsupported(exc: BaseException) -> bool:
    """Does this set_mtime error mean the server can't set dates at all (not just this once)?"""
    if isinstance(exc, ftplib.error_perm):
        return _reply_code(exc) in ('500', '501', '502', '504')
    if isinstance(exc, (IOError, OSError)) and not isinstance(exc, (socket.timeout, ConnectionError, EOFError)):
        return 'unsupported' in str(exc).lower()
    return False


def _looks_text(path: str) -> bool:
    """A plain text file (no NUL bytes in its first 8 KB) - safe to send in FTP text mode."""
    try:
        with open(path, 'rb') as fh:
            return b'\x00' not in fh.read(8192)
    except OSError:
        return False


def _reply_code(exc: BaseException) -> str:
    return str(exc).strip()[:3]


class FtpRemote(Remote):
    """
    FTP / FTPS. Written for the awkward servers game hosts run (TCAdmin, IIS, ...):
      * directories are detected with CWD first (SIZE on a folder is unreliable)
      * listings: MLSD when the server advertises it, else LIST (unix or DOS/IIS style)
      * every path command tries the absolute path first and, if refused, CWD + bare name
      * every command and reply goes to self.log (the Log tab)
    """

    def __init__(self, settings: ConnectionSettings, tls: bool = False, use_mlsd: bool = True):
        super().__init__(settings)
        self.tls = tls
        self.ftp = None
        self._use_mlsd = use_mlsd
        self._mlsd_ok = use_mlsd
        self._features = ''
        self._home = '/'
        self._prefer_rel = False

    def _login(self):
        s = self.s
        if self.tls:
            ctx = ssl.create_default_context()
            # game hosts mostly use self-signed certificates
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ftp = LoggedFTPTLS(context=ctx, timeout=s.timeout, encoding=FTP_ENCODING)
        else:
            ftp = LoggedFTP(timeout=s.timeout, encoding=FTP_ENCODING)
        ftp.log_fn = lambda m: self.log(m)
        ftp.early_key = (s.host.lower(), s.port)
        ftp.early_cmd = ftp.early_key not in _EARLY_REFUSED
        ftp.connect(s.host, s.port)
        try:
            if self.tls:
                ftp.auth()
                der = ftp.sock.getpeercert(binary_form=True) or b''
                TRUST.check('ftps', s.host, s.port, cert_fingerprint(der), 'certificate', cert_details(der))
            ftp.login(s.username, s.password)
            if self.tls:
                ftp.prot_p()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
            raise
        ftp.set_pasv(True)
        self.ftp = ftp
        self._prefer_rel = False
        info_key = (s.host.lower(), s.port, s.username, self.tls)
        known = _SERVER_INFO.get(info_key)
        if known:
            self._features = known[0]
        else:
            try:
                self._features = ftp.sendcmd('FEAT').upper()
            except Exception:
                self._features = ''

        def opts(cmd):
            # servers with MFMT get commands sent back-to-back anyway (set_mtime_later): these
            # then share the round trip of the TYPE I below
            try:
                if 'MFMT' in self._features:
                    ftp.send_later(cmd)
                else:
                    ftp.sendcmd(cmd)
            except Exception:
                pass
        if 'UTF8' in self._features:
            # IIS and others send names in their own codepage until asked
            opts('OPTS UTF8 ON')
        self.preserves_mtime = 'MFMT' in self._features
        self._mlsd_ok = self._use_mlsd and 'MLST' in self._features
        if self._mlsd_ok:
            opts('OPTS MLST type;size;modify;unix.mode;')
        self._binary()
        if known:
            self._home = known[1]
        else:
            try:
                self._home = norm_remote(ftp.pwd())
                if self._features:
                    _SERVER_INFO[info_key] = (self._features, self._home)
            except Exception:
                self._home = '/'
        self.connected = True

    def close(self):
        self.connected = False
        self._dirs_known.clear()
        if self.ftp is not None:
            try:
                self.ftp.quit()
            except Exception:
                try:
                    self.ftp.close()
                except Exception:
                    pass
        self.ftp = None

    def park(self):
        self.ftp.drain()              # the last files' dates (their refusals still go to the old log)
        self.ftp.cur_dir = None       # another connection may remove that folder meanwhile
        super().park()

    def still_alive(self, ask):
        sk = self.ftp.sock
        sk.settimeout(ALIVE_TIMEOUT)
        try:
            # nothing should be waiting: if there is, it is the server's goodbye
            if select.select([sk], [], [], 0)[0]:
                return False
            return not ask or self.ftp.voidcmd('NOOP')[:1] == '2'
        finally:
            sk.settimeout(self.s.timeout)

    def pwd(self):
        return norm_remote(self.ftp.pwd())

    def _binary(self):
        """Make sure the server is in binary mode (TYPE I). Costs nothing when it already is
        (the connection remembers the current type)."""
        try:
            self.ftp.voidcmd('TYPE I')
        except ftplib.error_perm:
            pass

    def kill(self):
        """Drop the connection NOW (from another thread), e.g. on Cancel. Never reuse after this."""
        self.connected = False
        f = self.ftp
        if f is None:
            return
        for sk in (getattr(f, 'data_sock', None), getattr(f, 'sock', None)):
            if sk is None:
                continue
            try:
                sk.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sk.close()
            except Exception:
                pass

    def _cwd(self, d: str):
        """CWD that copes with servers where '/x' is not the same as the PWD tree."""
        d = norm_remote(d)
        try:
            self.ftp.cwd(d)
            return
        except ftplib.error_perm as e:
            if _reply_code(e) in ('530', '532'):
                raise
            home = self._home.rstrip('/')
            if home and (d == home or d.startswith(home + '/')):
                rel = d[len(home):].lstrip('/')
                self.ftp.cwd(self._home)
                if rel:
                    self.ftp.cwd(rel)
                return
            raise

    def _op(self, cmd: str, path: str, fn):
        """Run fn(path_string). If the server refuses the absolute path, retry as
        CWD <folder> + bare name. Raises FtpOpError naming the command and path."""
        path = norm_remote(path)
        first = None
        if not self._prefer_rel:
            try:
                return fn(path)
            except ftplib.error_perm as e:
                if _reply_code(e) in ('530', '532'):
                    raise
                first = e
        d, n = posixpath.split(path)
        if not n:
            raise FtpOpError(cmd, path, str(first))
        try:
            self._cwd(d)
            result = fn(n)
        except ftplib.error_perm as e2:
            if first is None:
                raise FtpOpError(cmd, path, str(e2), f'CWD {d} first') from e2
            raise FtpOpError(cmd, path, str(first), f'CWD {d} then {cmd} {n}: {e2}') from e2
        if first is not None:
            self._prefer_rel = True
            self.log(f'Note: this server refused the full path ({first}); using CWD + file name from now on.')
        return result

    @property
    def listing_mtime_exact(self):
        # MLSD dates are UTC to the second; LIST has none we can use (local time zone, minutes)
        return self._mlsd_ok

    def _mdtm(self, path):
        try:
            resp = self._op('MDTM', path, lambda p: self.ftp.voidcmd('MDTM ' + p))
            return _parse_ftp_time(resp.split(None, 1)[1])
        except (ftplib.error_perm, ftplib.error_reply, IndexError):
            return None

    def precise_mtime(self, path) -> Optional[int]:
        """UTC modified time of one file via MDTM - only for servers whose LIST has no usable
        date (no MLSD): LIST dates are in the server's own time zone and minute-accurate."""
        if self._mlsd_ok:
            return None
        return self._mdtm(path)

    def file_size(self, path) -> Optional[int]:
        """SIZE of a file, or None. (Not trusted to tell files from folders.)"""
        try:
            self._binary()
            resp = self._op('SIZE', path, lambda p: self.ftp.voidcmd('SIZE ' + p))
            return int(resp.split(None, 1)[1])
        except (ftplib.error_perm, ftplib.error_reply, IndexError, ValueError):
            return None

    def _is_dir_cwd(self, path) -> bool:
        try:
            self._cwd(path)
            return True
        except ftplib.error_perm as e:
            if _reply_code(e) in ('530', '532'):
                raise
            return False

    def _list_lines(self, arg_cmd: str) -> List[str]:
        # names that are not UTF-8 come through as placeholders (see FTP_ENCODING), so a listing
        # can't fail half-way and leave the server's reply unread
        lines = []
        self.ftp.retrlines(arg_cmd, lines.append)
        return lines

    def listdir(self, path):
        path = norm_remote(path)
        out = []
        if self._mlsd_ok:
            def mlsd(p):
                return list(self.ftp.mlsd(p))
            try:
                for name, facts in self._op('MLSD', path, mlsd):
                    typ = facts.get('type', '').lower()
                    if typ in ('cdir', 'pdir') or name in ('.', '..'):
                        continue
                    is_dir = typ == 'dir'
                    size = int(facts.get('size', 0) or 0) if not is_dir else 0
                    mt = _parse_ftp_time(facts['modify']) if 'modify' in facts else None
                    try:
                        mode = int(facts['unix.mode'], 8) & 0o7777 if 'unix.mode' in facts else None
                    except ValueError:
                        mode = None
                    out.append(RemoteEntry(name, is_dir, size, mt, mode))
                return out
            except FtpOpError as e:
                if _reply_code(e) in ('500', '501', '502', '504'):
                    self._mlsd_ok = False
                self.log(f'MLSD failed ({e.reply}); using LIST instead.')

        def lst(p):
            return self._list_lines('LIST ' + p)
        try:
            lines = self._op('LIST', path, lst)
        except FtpOpError as first:
            # some servers only list the current folder
            try:
                self._cwd(path)
                lines = self._list_lines('LIST')
            except ftplib.error_perm:
                raise first
        unparsed = []
        for ln in lines:
            e = parse_list_line(ln)
            if e:
                out.append(e)
            elif ln.strip() and not ln.lower().startswith('total'):
                unparsed.append(ln)
        for ln in unparsed[:5]:
            self.log(f'Could not understand this LIST line (skipped): {ln}')
        return out

    def stat(self, path):
        """File, folder or None. Folder test = CWD (reliable); SIZE is only used
        for files, and the parent listing is the last word."""
        path = norm_remote(path)
        if path == '/':
            return RemoteEntry('/', True)
        name = posixpath.basename(path)
        if self.ftp.no_codes:                   # each refusal costs seconds there: look in the listing
            e = self._listed(path)
            if e is not None:
                return e
        if self._is_dir_cwd(path):
            return RemoteEntry(name, True)
        size = self.file_size(path)
        if size is not None:
            return RemoteEntry(name, False, size, self._mdtm(path))
        return self._listed(path)

    def _listed(self, path):
        """The entry for `path` in the listing of its folder, or None."""
        name = posixpath.basename(path)
        try:
            for e in self.listdir(posixpath.dirname(path)):
                if e.name == name:
                    return e
        except ftplib.error_perm:
            pass
        return None

    def stat_file(self, path):
        """Look in the folder's listing first: stat() starts with CWD, and some game hosts do not
        answer a CWD to a file properly."""
        path = norm_remote(path)
        return self._listed(path) or self.stat(path)

    def mkdir(self, path):
        """Create a folder. Returns False if it was already there, True if just created.
        A refused MKD is usually "already exists" - said in words by most servers, or as a bare
        550 by vsftpd and friends; one CWD tells. Only then is CWD <parent> + MKD <name> tried
        (for servers that refuse absolute paths)."""
        path = norm_remote(path)

        def exists(reply: str) -> bool:
            r = reply.lower()
            return 'exist' in r or 'already' in r
        if not self._prefer_rel:
            try:
                self.ftp.voidcmd('MKD ' + path)
                return True
            except ftplib.error_perm as e:
                if _reply_code(e) in ('530', '532'):
                    raise
                if exists(str(e)) or self._is_dir_cwd(path):
                    return False
        try:
            self._op('MKD', path, lambda p: self.ftp.voidcmd('MKD ' + p))
            return True
        except FtpOpError as e:
            if exists(e.reply):
                return False
            raise

    def remove(self, path):
        self._op('DELE', path, lambda p: self.ftp.voidcmd('DELE ' + p))

    def rmdir(self, path):
        self._op('RMD', path, lambda p: self.ftp.voidcmd('RMD ' + p))

    def rename(self, old, new):
        old, new = norm_remote(old), norm_remote(new)
        try:
            if self._prefer_rel:
                raise ftplib.error_perm('550 skip absolute')
            self.ftp.rename(old, new)
            return
        except ftplib.error_perm as e:
            if _reply_code(e) in ('530', '532'):
                raise
            err = e
        if posixpath.dirname(old) == posixpath.dirname(new):
            try:
                self._cwd(posixpath.dirname(old))
                self.ftp.rename(posixpath.basename(old), posixpath.basename(new))
                return
            except ftplib.error_perm as e2:
                raise FtpOpError('RNFR/RNTO', f'{old} -> {new}', str(e2)) from e2
        raise FtpOpError('RNFR/RNTO', f'{old} -> {new}', str(err))

    def set_mtime(self, path, mtime):
        ts = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime('%Y%m%d%H%M%S')
        self._op('MFMT', path, lambda p: self.ftp.voidcmd(f'MFMT {ts} {p}'))

    def set_mtime_later(self, path, mtime, on_error: Callable[[BaseException], None]) -> bool:
        """Send MFMT without waiting for the answer (see _FtpLog.send_later): saves a round trip
        per uploaded file. Returns False when it must be done the normal way (servers that
        need CWD + bare names). A refusal comes to on_error with the next command."""
        if self._prefer_rel:
            return False
        ts = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime('%Y%m%d%H%M%S')
        self.ftp.send_later(f'MFMT {ts} {norm_remote(path)}', lambda cmd, e: on_error(e))
        return True

    def chmod(self, path, mode):
        self._op('SITE CHMOD', path, lambda p: self.ftp.voidcmd(f'SITE CHMOD {mode & 0o7777:o} {p}'))

    def _resume_spans(self, end):
        # only the tail, read up to the end of the server's file: stopping an FTP download early
        # leaves some servers' replies out of step with the next command (the STOR that follows)
        start = max(0, end - RESUME_CHECK)
        return [(start, end - start)]

    def upload(self, local, remote, progress, cancel=None, resume=False, allow_complete=True):
        """STOR the file. With resume=True (we started this upload earlier and the link dropped) the
        part the server already has is not sent again: REST <size> + STOR, or APPE on servers
        that refuse REST. If the server's copy is already complete nothing is sent."""
        self._check_cancel(cancel)
        total = os.path.getsize(local)

        def cb(block):
            progress(len(block))
            self._check_cancel(cancel)
            UP_LIMIT.take(len(block), cancel)
        self._binary()
        offset = 0
        if resume and total > 0:
            have = self.file_size(remote)
            if have is not None and 0 < have <= total and (have < total or allow_complete):
                if self._resume_ok(local, remote, have):
                    offset = have
                else:
                    self.log(f'Resume: the copy of {remote} on the server is a different file - sending all of it.')
        if offset >= total > 0:
            progress(total)
            self.log(f'Resume: {remote} is already complete on the server.')
            return
        if offset:
            self.log(f'Resume: continuing {remote} at byte {offset} of {total}.')
            progress(offset)

        def go(p):
            with open(local, 'rb') as fh:
                if not offset:
                    self.ftp.storbinary('STOR ' + p, fh, CHUNK, cb)
                    return
                fh.seek(offset)
                try:
                    self.ftp.storbinary('STOR ' + p, fh, CHUNK, cb, rest=offset)
                except ftplib.error_perm as e:
                    if _reply_code(e) not in ('500', '501', '502', '504'):
                        raise
                    self.log('Server refused REST - using APPE to resume.')
                    fh.seek(offset)
                    self.ftp.storbinary('APPE ' + p, fh, CHUNK, cb)
        try:
            self._op('STOR', remote, go)
        except FtpOpError as e:
            # Some game-host servers refuse script files (.bat, .sh ...) sent in binary mode but take
            # them in text mode, which is how many FTP programs send those. A text
            # file the server refused gets one more try that way.
            if offset or _reply_code(e) != '550' or not _looks_text(local):
                raise
            self.log(f'The server refused {posixpath.basename(remote)} in binary mode ({e.reply}); sending it in '
                     f'text mode instead.')

            def go_text(p):
                try:
                    self.ftp.voidcmd('TYPE A')
                    with open(local, 'rb') as fh, self.ftp.transfercmd('STOR ' + p) as conn:
                        for line in fh:          # FTP text mode: every line ends in CRLF
                            if line.endswith(b'\n') and not line.endswith(b'\r\n'):
                                line = line[:-1] + b'\r\n'
                            conn.sendall(line)
                            cb(line)
                        if isinstance(conn, ssl.SSLSocket):
                            conn.unwrap()
                    self.ftp.voidresp()
                finally:
                    try:
                        self._binary()
                    except Exception:
                        pass
            self._op('STOR', remote, go_text)

    def download(self, remote, local, progress, cancel=None, expect=None):
        """RETR into <local>.part, then rename. A `.part` left by a dropped link is continued
        (REST) when its sidecar says it belongs to the same remote file (size + date)."""
        tmp = local + '.part'
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        self._binary()
        offset = _part_offset(tmp, expect)
        if offset:
            self.log(f'Resume: continuing {remote} at byte {offset}.')
            progress(offset)
        _part_meta_write(tmp, expect)
        keep = [True]

        def go(p):
            with open(tmp, 'ab' if offset else 'wb') as fh:
                def cb(block):
                    self._check_cancel(cancel)
                    DOWN_LIMIT.take(len(block), cancel)
                    fh.write(block)
                    progress(len(block))
                if offset:
                    self.ftp.retrbinary('RETR ' + p, cb, CHUNK, rest=offset)
                else:
                    self.ftp.retrbinary('RETR ' + p, cb, CHUNK)
        try:
            self._op('RETR', remote, go)
            if expect and expect[0] and os.path.getsize(tmp) < expect[0]:
                raise EOFError(f'Download of {remote} ended early ({os.path.getsize(tmp)} of {expect[0]} bytes)')
            os.replace(tmp, local)
            keep[0] = False
        except CancelledError:
            keep[0] = False
            raise
        except ftplib.error_perm:
            keep[0] = False
            raise
        except BaseException:
            if cancel is not None and cancel.is_set():
                keep[0] = False
            raise
        finally:
            if not keep[0]:
                _part_remove(tmp)

    def read_range(self, remote, offset, length):
        self._binary()
        out = bytearray()

        def go(p):
            conn = self.ftp.transfercmd('RETR ' + p, rest=offset or None)
            try:
                while len(out) < length:
                    chunk = conn.recv(min(65536, length - len(out)))
                    if not chunk:
                        break
                    out.extend(chunk)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            try:
                self.ftp.voidresp()
            except Exception:
                pass
        self._op('RETR', remote, go)
        return bytes(out)

    def download_range(self, remote, offset, length, write, cancel=None):
        self._binary()

        def go(p):
            conn = self.ftp.transfercmd('RETR ' + p, rest=offset or None)
            got = 0
            try:
                while got < length:
                    self._check_cancel(cancel)
                    chunk = conn.recv(min(CHUNK, length - got))
                    if not chunk:
                        break
                    DOWN_LIMIT.take(len(chunk), cancel)
                    write(chunk)
                    got += len(chunk)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if got < length:
                raise EOFError(f'Range of {p} ended early ({got} of {length} bytes)')
            # stopped mid-file on purpose: the server answers 426/451 (or 226); either is fine
            try:
                self.ftp.voidresp()
            except (ftplib.error_temp, ftplib.error_perm, ftplib.error_reply):
                pass
        self._op('RETR', remote, go)


# ------------------------------------------------------------------------------------- SFTP
class SftpRemote(Remote):
    def __init__(self, settings: ConnectionSettings):
        super().__init__(settings)
        self.client = None
        self.sftp = None

    def _login(self):
        if paramiko is None:
            raise FriendlyError("SFTP needs the 'paramiko' package. Run: pip install paramiko")
        s = self.s
        sock = socket.create_connection((s.host, s.port), timeout=s.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        transport = paramiko.Transport(sock, default_window_size=SFTP_WINDOW,
                                       default_max_packet_size=SFTP_MAX_PACKET)
        transport.banner_timeout = s.timeout
        t_start = time.time()
        try:
            try:
                transport.start_client(timeout=s.timeout)
                self._check_host_key(transport)
                self._authenticate(transport)
                if not transport.is_authenticated():
                    raise paramiko.AuthenticationException('not authenticated')
            except (paramiko.AuthenticationException, TrustError, FriendlyError):
                raise
            except paramiko.SSHException:
                if time.time() - t_start >= s.timeout - 0.5:
                    raise socket.timeout('SSH handshake timed out')
                raise
            transport.set_keepalive(30)
            self.sftp = paramiko.SFTPClient.from_transport(transport, window_size=SFTP_WINDOW,
                                                           max_packet_size=SFTP_MAX_PACKET)
            self.sftp.get_channel().settimeout(s.timeout)
        except Exception:
            try:
                transport.close()
            except Exception:
                pass
            raise
        self.client = transport
        self.preserves_mtime = True
        self.connected = True

    def _check_host_key(self, transport):
        """Known key -> carry on. New key -> TrustError (the window asks once). A key that differs
        from the remembered one -> TrustError(changed). Keys already in ~/.ssh/known_hosts count."""
        s = self.s
        key = transport.get_remote_server_key()
        fp, typ = ssh_fingerprint(key), key.get_name()
        if TRUST.get('sftp', s.host, s.port) is None:
            try:
                hk = paramiko.HostKeys(os.path.expanduser('~/.ssh/known_hosts'))
                name = s.host if s.port == 22 else f'[{s.host}]:{s.port}'
                entry = hk.lookup(name)
                if entry and typ in entry and entry[typ] == key:
                    TRUST.accept('sftp', s.host, s.port, fp, typ)
            except Exception:
                pass
        TRUST.check('sftp', s.host, s.port, fp, typ)

    def _load_key(self, path: str):
        s = self.s
        path = os.path.expanduser(path.strip().strip('"'))
        if not os.path.isfile(path):
            raise FriendlyError(f'SSH key file not found: {path}')
        if path.lower().endswith('.ppk'):
            raise FriendlyError('That is a PuTTY .ppk key. In PuTTYgen choose Conversions > Export OpenSSH key, '
                                'then pick the exported file.')
        last = None
        for cls in [getattr(paramiko, n, None) for n in ('Ed25519Key', 'ECDSAKey', 'RSAKey', 'DSSKey')]:
            if cls is None:
                continue
            try:
                return cls.from_private_key_file(path, password=s.password or None)
            except paramiko.PasswordRequiredException:
                raise FriendlyError('This SSH key is protected with a passphrase - type it in the password box.')
            except (paramiko.SSHException, ValueError) as e:
                last = e
        raise FriendlyError(f'Could not read the SSH key {os.path.basename(path)}: {last}')

    def _try_key(self, transport, key) -> bool:
        try:
            transport.auth_publickey(self.s.username, key)
        except paramiko.AuthenticationException:
            return False
        return transport.is_authenticated()

    def _authenticate(self, transport):
        """Key file first (when given), then agent keys (no password typed), then password /
        keyboard-interactive - the way most game hosts want it."""
        s = self.s
        if s.key_file:
            if self._try_key(transport, self._load_key(s.key_file)):
                self.log('Logged in with SSH key.')
                return
            if not s.password:
                raise paramiko.AuthenticationException('the server did not accept that SSH key')
        if s.use_agent and not s.password and not s.key_file:
            try:
                keys = list(paramiko.Agent().get_keys())[:4]
            except Exception:
                keys = []
            for k in keys:
                if self._try_key(transport, k):
                    self.log('Logged in with a key from the SSH agent.')
                    return
        try:
            transport.auth_password(s.username, s.password)
        except paramiko.BadAuthenticationType as e:
            if 'keyboard-interactive' not in (e.allowed_types or []) and 'password' not in (e.allowed_types or []):
                raise FriendlyError('This server only accepts SSH keys. Pick your private key file under '
                                    '"SSH key" in the Connect window.')

            def handler(title, instructions, fields):
                return [s.password for _ in fields]
            transport.auth_interactive(s.username, handler)

    def close(self):
        self.connected = False
        self._dirs_known.clear()
        for obj in (self.sftp, self.client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self.sftp = self.client = None

    def kill(self):
        self.connected = False
        for o in (self.client, self.sftp):
            try:
                if o is not None:
                    o.close()
            except Exception:
                pass

    def still_alive(self, ask):
        if not self.client.is_active():
            return False
        ch = self.sftp.get_channel()
        ch.settimeout(ALIVE_TIMEOUT)
        try:
            return not ask or bool(self.sftp.normalize('.'))
        finally:
            ch.settimeout(self.s.timeout)

    def pwd(self):
        return norm_remote(self.sftp.normalize('.'))

    def listdir(self, path):
        out = []
        for a in self.sftp.listdir_attr(norm_remote(path)):
            is_dir = stat_mod.S_ISDIR(a.st_mode or 0)
            if stat_mod.S_ISLNK(a.st_mode or 0):
                try:
                    is_dir = stat_mod.S_ISDIR(self.sftp.stat(rjoin(path, a.filename)).st_mode)
                except IOError:
                    pass
            out.append(RemoteEntry(a.filename, is_dir, 0 if is_dir else a.st_size or 0,
                                   int(a.st_mtime) if a.st_mtime is not None else None,
                                   stat_mod.S_IMODE(a.st_mode) if a.st_mode is not None else None))
        return out

    def stat(self, path):
        path = norm_remote(path)
        try:
            a = self.sftp.stat(path)
        except IOError:
            return None
        is_dir = stat_mod.S_ISDIR(a.st_mode or 0)
        return RemoteEntry(posixpath.basename(path) or '/', is_dir, 0 if is_dir else a.st_size or 0,
                           int(a.st_mtime) if a.st_mtime is not None else None,
                           stat_mod.S_IMODE(a.st_mode) if a.st_mode is not None else None)

    def mkdir(self, path):
        self.sftp.mkdir(norm_remote(path))

    def remove(self, path):
        self.sftp.remove(norm_remote(path))

    def replace(self, src, dst, backup=None):
        try:
            self.sftp.posix_rename(norm_remote(src), norm_remote(dst))   # OpenSSH: atomic overwrite
            return
        except IOError:
            pass
        super().replace(src, dst, backup)

    def rmdir(self, path):
        self.sftp.rmdir(norm_remote(path))

    def rename(self, old, new):
        self.sftp.rename(norm_remote(old), norm_remote(new))

    def set_mtime(self, path, mtime):
        self.sftp.utime(norm_remote(path), (int(mtime), int(mtime)))

    def chmod(self, path, mode):
        self.sftp.chmod(norm_remote(path), mode & 0o7777)

    def upload(self, local, remote, progress, cancel=None, resume=False, allow_complete=True):
        remote = norm_remote(remote)
        total = os.path.getsize(local)
        offset = 0
        if resume and total > 0:
            try:
                have = self.sftp.stat(remote).st_size or 0
            except IOError:
                have = 0
            if have == total and allow_complete:
                offset = total
            elif 0 < have < total:
                # go back a little: the last blocks of a pipelined write may not have landed
                offset = max(0, have - SFTP_RESUME_BACK) // CHUNK * CHUNK
            if offset and not self._resume_ok(local, remote, offset):
                self.log(f'Resume: the copy of {remote} on the server is a different file - sending all of it.')
                offset = 0
        if offset >= total > 0:
            progress(total)
            self.log(f'Resume: {remote} is already complete on the server.')
            return
        if offset:
            self.log(f'Resume: continuing {remote} at byte {offset} of {total}.')
            progress(offset)
        with open(local, 'rb') as src:
            if offset:
                src.seek(offset)
                dst = self.sftp.open(remote, 'r+')
                dst.seek(offset)
            else:
                dst = self.sftp.open(remote, 'wb')
            with dst:
                try:
                    dst.set_pipelined(True)
                except Exception:
                    pass
                while True:
                    self._check_cancel(cancel)
                    block = src.read(CHUNK)
                    if not block:
                        break
                    UP_LIMIT.take(len(block), cancel)
                    dst.write(block)
                    progress(len(block))

    def download(self, remote, local, progress, cancel=None, expect=None):
        tmp = local + '.part'
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        offset = _part_offset(tmp, expect)
        if offset:
            self.log(f'Resume: continuing {remote} at byte {offset}.')
            progress(offset)
        _part_meta_write(tmp, expect)
        keep = True
        try:
            with self.sftp.open(norm_remote(remote), 'rb') as src, open(tmp, 'ab' if offset else 'wb') as dst:
                if offset:
                    src.seek(offset)
                try:
                    src.prefetch()
                except Exception:
                    pass
                while True:
                    self._check_cancel(cancel)
                    block = src.read(CHUNK)
                    if not block:
                        break
                    DOWN_LIMIT.take(len(block), cancel)
                    dst.write(block)
                    progress(len(block))
            if expect and expect[0] and os.path.getsize(tmp) < expect[0]:
                raise EOFError(f'Download of {remote} ended early ({os.path.getsize(tmp)} of {expect[0]} bytes)')
            os.replace(tmp, local)
            keep = False
        except (CancelledError, FileNotFoundError, PermissionError):
            keep = False
            raise
        except BaseException:
            if cancel is not None and cancel.is_set():
                keep = False
            raise
        finally:
            if not keep:
                _part_remove(tmp)

    def read_range(self, remote, offset, length):
        with self.sftp.open(norm_remote(remote), 'rb') as f:
            if offset:
                f.seek(offset)
            return f.read(length)

    def download_range(self, remote, offset, length, write, cancel=None):
        step = 32768
        batch = 256          # 8 MB of requests in flight per batch
        with self.sftp.open(norm_remote(remote), 'rb') as f:
            pos, end = offset, offset + length
            while pos < end:
                self._check_cancel(cancel)
                chunks = []
                p = pos
                while p < end and len(chunks) < batch:
                    n = min(step, end - p)
                    chunks.append((p, n))
                    p += n
                for data in f.readv(chunks):
                    self._check_cancel(cancel)
                    DOWN_LIMIT.take(len(data), cancel)
                    write(data)
                pos = p


def make_remote(settings: ConnectionSettings) -> Remote:
    proto = settings.protocol.upper()
    if proto == 'SFTP':
        return SftpRemote(settings)
    if proto == 'FTPS':
        return FtpRemote(settings, tls=True)
    if proto == 'FTP':
        return FtpRemote(settings, tls=False)
    raise FriendlyError(f'Unknown protocol: {settings.protocol}')


# ------------------------------------------------------------ connections kept open between jobs
POOL_IDLE = 120.0          # seconds an unused connection stays logged in
ALIVE_TIMEOUT = 4.0        # ... and how long to wait for its answer before logging in afresh


class ConnectionPool:
    """Logged-in connections left by finished jobs. Logging in costs about nine round trips, and some
    hosts add a delay of their own; the next transfer to the same server skips all that."""

    def __init__(self):
        self._lk = threading.Lock()
        self._idle = []            # (time parked, settings, remote), oldest first
        self._reaping = False

    @staticmethod
    def _discard(remotes):
        for r in remotes:
            try:
                sk = getattr(getattr(r, 'ftp', None), 'sock', None)
                if sk is not None:
                    sk.settimeout(ALIVE_TIMEOUT)
                r.close()
            except Exception:
                pass

    def _pop(self, match) -> list:
        with self._lk:
            out = [e for e in self._idle if match(e)]
            self._idle = [e for e in self._idle if not match(e)]
        return [e[2] for e in out]

    def give(self, remote: Remote):
        """Keep a connection in good order for later; one that is not is closed."""
        try:
            remote.park()
        except Exception:
            self._discard([remote])
            return
        with self._lk:
            entry = (time.monotonic(), dataclasses.replace(remote.s), remote)
            full = sum(e[1] == entry[1] for e in self._idle) >= MAX_WORKERS
            if not full:
                self._idle.append(entry)
                if not self._reaping:
                    self._reaping = True
                    threading.Thread(target=self._reap, daemon=True, name='maddrop-idle').start()
        if full:
            self._discard([remote])

    def take(self, settings: ConnectionSettings) -> Optional[Remote]:
        """A connection that still works, or None. When one turns out dead, the others for that
        server most likely are too (sleep, a network change): none of them is tried."""
        with self._lk:
            entry = next((e for e in reversed(self._idle) if e[1] == settings), None)
            if entry is None:
                return None
            self._idle.remove(entry)
        t, _, remote = entry
        try:
            if remote.still_alive(ask=time.monotonic() - t > 5):
                return remote
        except Exception:
            pass
        for r in [remote] + self._pop(lambda e: e[1] == settings):
            r.kill()
        return None

    def drop(self, settings: ConnectionSettings) -> int:
        """Log out every idle connection to this server. Returns how many there were."""
        where = (settings.host.lower(), settings.port)
        gone = self._pop(lambda e: (e[1].host.lower(), e[1].port) == where)
        self._discard(gone)
        return len(gone)

    def _reap(self):
        while True:
            time.sleep(min(5.0, POOL_IDLE / 4))
            old = time.monotonic() - POOL_IDLE
            self._discard(self._pop(lambda e: e[0] < old))
            with self._lk:
                if not self._idle:
                    self._reaping = False
                    return


POOL = ConnectionPool()


class PooledRemote:
    """A Remote whose connect() takes an idle connection when there is one, and whose close() leaves
    it for the next job. Everything else goes to the real Remote. After any error that could leave
    an unread reply or a half-sent file behind, close() really closes."""

    def __init__(self, settings: ConnectionSettings):
        self.__dict__.update(_r=make_remote(settings), _dirty=False)

    def __getattr__(self, name):
        v = getattr(self._r, name)
        if not callable(v) or name == 'log':
            return v

        def call(*a, **k):
            if name in ('read_range', 'download_range') and isinstance(self._r, FtpRemote):
                self.__dict__['_dirty'] = True         # these may stop in the middle of a file
            try:
                return v(*a, **k)
            except BaseException as e:
                if not self._harmless(e):
                    self.__dict__['_dirty'] = True
                raise
        return call

    def __setattr__(self, name, value):
        setattr(self._r, name, value)

    def _harmless(self, e) -> bool:
        """The server just said no to one command."""
        if isinstance(self._r, FtpRemote):
            return isinstance(e, ftplib.error_perm) and _reply_code(e) not in ('530', '532')
        return isinstance(e, OSError) and not isinstance(e, (socket.timeout, ConnectionError))

    def _swap(self, remote):
        remote.log = self._r.log
        self.__dict__.update(_r=remote, _dirty=False)

    def connect(self):
        if self._r.connected:
            return
        idle = POOL.take(self._r.s)
        if idle is not None:
            self._swap(idle)
            self._r.log('Using a connection that is still open.')
            return
        self._r.connect()
        self.__dict__['_dirty'] = False

    def close(self):
        r = self._r
        if r.connected and not self._dirty:
            self._swap(make_remote(r.s))
            POOL.give(r)
        else:
            r.close()

    def kill(self):
        self._r.kill()


def test_connection(settings: ConnectionSettings) -> Tuple[bool, str]:
    """Returns (ok, message). Only raises TrustError (new / changed server identity) so the
    window can ask the user."""
    r = None
    try:
        r = make_remote(settings)
        r.connect()
        cwd = r.pwd()
        try:
            n = len(r.listdir(cwd))
            extra = f' It contains {n} item(s).'
        except Exception:
            extra = ''
        return True, f'Connected with {settings.protocol}. Starting folder: {cwd}.{extra}'
    except TrustError:
        raise
    except Exception as e:
        return False, friendly_error(e, settings.host, settings.port, settings.protocol)
    finally:
        if r is not None:
            r.close()


# ------------------------------------------------------------------------- 7 Days to Die
def _has_modinfo(folder: str) -> bool:
    try:
        return any(n.lower() == 'modinfo.xml' and os.path.isfile(os.path.join(folder, n))
                   for n in os.listdir(folder))
    except OSError:
        return False


def check_mod_folder(path: str) -> dict:
    """
    Classify a local item for 7 Days to Die:
      ok      - folder directly contains ModInfo.xml
      nested  - ModInfo.xml is one level deeper (inner = those sub-folders)
      missing - no ModInfo.xml here or one level down
      file    - a single file (archives like .zip need extracting first)
    """
    if os.path.isfile(path):
        ext = os.path.splitext(path)[1].lower()
        return {'status': 'file', 'archive': ext in ('.zip', '.rar', '.7z', '.tar', '.gz'), 'inner': []}
    if _has_modinfo(path):
        return {'status': 'ok', 'inner': []}
    inner = []
    try:
        for n in sorted(os.listdir(path), key=str.lower):
            sub = os.path.join(path, n)
            if os.path.isdir(sub) and _has_modinfo(sub):
                inner.append(sub)
    except OSError:
        pass
    if inner:
        return {'status': 'nested', 'inner': inner}
    return {'status': 'missing', 'inner': []}


# --------------------------------------------------------------------------- transfer engine
class Reporter:
    """Receives progress. Override what you need (the GUI and the tests do)."""
    def log(self, message: str): pass
    def file_progress(self, name: str, done: int, total: int): pass
    def overall_progress(self, done: int, total: int, files_done: int, files_total: int): pass
    def file_event(self, name: str, status: str, size: int): pass
    def scan_progress(self, folders: int, files: int, current: str, skipped: int): pass
    def scan_done(self, folders: int, files: int, skipped: int): pass
    def connections(self, active: int, wanted: int): pass
    def delete_progress(self, done: int, total: int, scanning: bool): pass


@dataclass
class FileTask:
    local: str
    remote: str
    size: int
    mtime: int
    rel: str


@dataclass
class Plan:
    files: List[FileTask] = field(default_factory=list)
    dirs: List[str] = field(default_factory=list)
    roots: List[Tuple[str, str]] = field(default_factory=list)
    total_bytes: int = 0


@dataclass
class Result:
    uploaded: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    failed_tasks: List['FileTask'] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    cancelled: bool = False
    stopped_early: str = ''
    bytes_sent: int = 0
    junk_skipped: int = 0

    def summary(self) -> str:
        parts = [f'{len(self.uploaded)} uploaded', f'{len(self.skipped)} skipped (unchanged)']
        if self.deleted:
            parts.append(f'{len(self.deleted)} deleted from server')
        if self.junk_skipped:
            parts.append(f'{self.junk_skipped} junk item(s) left out')
        if self.failed:
            parts.append(f'{len(self.failed)} FAILED')
        if self.cancelled:
            parts.append('CANCELLED')
        return ', '.join(parts)


def _is_junk(name: str, skip_junk: bool) -> bool:
    return skip_junk and name.lower() in JUNK_NAMES


def build_plan(local_paths: List[str], remote_base: str, skip_junk: bool = True) -> Plan:
    """Work out what to upload in one go (the engine itself streams; this is for tests/tools).
    A selected folder keeps its name under remote_base."""
    eng = Uploader(lambda: None, skip_junk=skip_junk)
    plan = Plan()
    eng._plan = plan
    eng._skip_junk = skip_junk
    for _ in eng._scan_local(local_paths, norm_remote(remote_base)):
        pass
    plan.dirs.sort(key=lambda d: (d.count('/'), d))
    return plan


class _Conn:
    """One connection to the server plus its retry logic. Each worker owns one."""

    def __init__(self, eng: '_Engine', idx: int):
        self.eng = eng
        self.idx = idx
        self.remote = None
        self.connected_before = False

    @property
    def connected(self) -> bool:
        return self.remote is not None and bool(self.remote.connected)

    def ensure(self):
        eng = self.eng
        if self.remote is None:
            self.remote = eng.make_remote()
            tag = f'[{self.idx + 1}] ' if eng.workers > 1 else ''
            if not eng.keep_open:
                self.remote.log = (lambda m, tag=tag: eng.rep.log(tag + m)) if tag else eng.rep.log
            with eng.lk:
                eng._conns.append(self)
        if not self.remote.connected:
            eng.rep.log(f"Connecting{' (connection %d)' % (self.idx + 1) if eng.workers > 1 else ''}...")
            self.remote.connect()
            self.connected_before = True
            eng.rep.log('Connected.' if eng.workers == 1 else f'Connection {self.idx + 1} ready.')

    def retry(self, desc, fn):
        eng = self.eng
        attempt = 0
        while True:
            if eng.cancel.is_set():
                raise CancelledError()
            logged_in = False
            try:
                self.ensure()
                logged_in = True
                return fn()
            except CancelledError:
                raise
            except Exception as e:
                if eng.cancel.is_set():
                    raise CancelledError()
                # "530 not logged in" on a connection that WAS logged in: the server dropped the
                # session's login (an idle logout, a server restart behind a proxy). Reconnecting
                # logs in again; if that login is refused, ensure() raises 530 and it is fatal.
                relogin = logged_in and isinstance(e, ftplib.error_perm) and str(e).startswith('530')
                if not (relogin or is_retryable(e, self.connected_before)) or attempt >= eng.retries:
                    raise
                attempt += 1
                delay = min(30.0, eng.retry_delay * 2 ** (attempt - 1))
                eng.rep.log(f'{desc}: {eng._fe(e)} Retrying ({attempt}/{eng.retries}) after reconnecting in {delay:g}s...')
                if self.remote is not None:
                    self.remote.close()
                eng._wait(delay)

    def kill(self):
        r = self.remote
        if r is not None:
            try:
                r.kill()
            except Exception:
                pass

    def close(self):
        r = self.remote
        if r is not None and not self.eng.keep_open:
            try:
                r.close()
            except Exception:
                pass


@dataclass
class Conflict:
    """A target file that already exists. Shown to the user by the GUI."""
    direction: str
    name: str
    src_size: int
    src_mtime: Optional[int]
    dst_size: int
    dst_mtime: Optional[int]


CONFLICT_MODES = ('ask', 'overwrite', 'skip', 'newer')


def _unique_name(name: str, taken) -> str:
    """'a.txt' -> 'a (1).txt' (first one not in `taken`)."""
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        cand = f'{stem} ({n}){ext}'
        if not taken(cand):
            return cand
        n += 1


class _Deferred(Exception):
    """A conflict dialog is already open: set this file aside and carry on with the next one."""


class _DirTask:
    __slots__ = ('remote',)

    def __init__(self, remote):
        self.remote = remote


class _ListTask:
    """Download: a server folder still to be listed."""
    __slots__ = ('remote', 'local', 'rel')

    def __init__(self, remote, local, rel):
        self.remote, self.local, self.rel = remote, local, rel


class _Engine:
    """
    Shared machinery for Uploader and Downloader.

    A scanner walks the source (local disk for uploads, the server for downloads) and drops
    each file into a queue the moment it is found. `workers` connections take files from the
    queue and transfer them, so the first file starts within a second or two instead of after
    the whole tree has been walked. Extra connections open only when there is work for them
    and are dropped quietly if the server refuses more logins.
    """
    scan_needs_conn = False
    big_lane = False              # keep one connection on the big files while small ones wait

    def __init__(self, make_remote_fn: Callable[[], Remote], reporter: Optional[Reporter] = None,
                 cancel: Optional[threading.Event] = None, retries: int = 3, retry_delay: float = 1.0,
                 host_desc: Tuple[str, int, str] = ('', 0, ''), workers: int = DEFAULT_WORKERS,
                 skip_junk: bool = True, keep_open: bool = False, conflict_mode: str = 'overwrite',
                 on_conflict: Optional[Callable[['Conflict'], Tuple[str, bool]]] = None):
        self.conflict_mode = conflict_mode if conflict_mode in CONFLICT_MODES else 'overwrite'
        self.resume = False
        self.on_conflict = on_conflict
        self._ask_lock = threading.Lock()
        self._sticky = None
        self.make_remote = make_remote_fn
        self.rep = reporter or Reporter()
        self.cancel = cancel or threading.Event()
        self.retries = retries
        self.retry_delay = retry_delay
        self.host_desc = host_desc
        self.workers = max(1, min(MAX_WORKERS, int(workers)))
        self.skip_junk = self._skip_junk = skip_junk
        self.keep_open = keep_open
        self.lk = threading.RLock()
        self.cv = threading.Condition(self.lk)
        self._conns = []
        self._reset()

    def _reset(self):
        self.q = collections.deque()
        self.big = collections.deque()    # big files, when big_lane is on
        self.big_busy = 0                 # ... and how many are being sent now
        self.lists_open = 0               # download: folders found but not listed yet
        self.roots_done = False
        self.scan_finished = False
        self.stop = False
        self.cancel_hit = False
        self.fatal = None
        self.files_total = self.bytes_total = 0
        self.files_done = self.done_bytes = 0
        self.inflight = 0
        self.holding = 0          # tasks taken by a worker and not finished (they may be put back)
        self.conn_fail = 0
        self.live = 0
        self.scan_folders = self.scan_files = self.junk = 0
        self.junk_names = collections.Counter()
        self._t_scan = 0.0
        self._dir_locks = {}
        self._partials = []
        self._conns = []
        self._extra_refused = False
        self._sticky = None
        self._deferred = collections.deque()
        self.res = None

    def _fe(self, e):
        return friendly_error(e, *self.host_desc)

    def _wait(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self.cancel.is_set():
                raise CancelledError()
            time.sleep(min(0.05, max(0.0, end - time.time())))

    def _overall(self):
        with self.lk:
            done = self.done_bytes + self.inflight
            total = max(self.bytes_total, done)
            args = (done, total, self.files_done, self.files_total)
        self.rep.overall_progress(*args)

    def _found(self, task, size: int, rel: str):
        """Scanner: a transferable file was found - queue it right away."""
        with self.cv:
            self.files_total += 1
            self.bytes_total += size
            self.scan_files += 1
            if self.stop and not self.cancel.is_set() and self.fatal is None:
                lost = True
            else:
                lost = False
                (self.big if self._is_big(task) else self.q).append(task)
                self.cv.notify()
        if lost:
            self._not_attempted([task])
            return
        self.rep.file_event(rel, 'queued', size)
        self._overall()

    def _scan_tick(self, current: str, force: bool = False):
        now = time.time()
        if not force and now - self._t_scan < 0.1:
            return
        self._t_scan = now
        self.rep.scan_progress(self.scan_folders, self.scan_files, current, self.junk)

    def _note_junk(self, name: str):
        with self.lk:
            self.junk += 1
            self.junk_names[name.lower()] += 1

    def _scan_finish(self):
        with self.cv:
            self.scan_finished = True
            self.cv.notify_all()
        self._scan_tick('', force=True)
        self.rep.scan_done(self.scan_folders, self.scan_files, self.junk)
        extra = ''
        if self.junk:
            extra = ' Left out as junk: ' + ', '.join(f'{n} x{c}' for n, c in self.junk_names.most_common(6)) + '.'
        self.rep.log(f'Scan finished: {self.scan_folders} folder(s), {self.scan_files} file(s) found.{extra}')

    def _is_big(self, task) -> bool:
        return self.big_lane and self.workers > 1 and getattr(task, 'size', 0) >= BIG_FILE

    def _take(self, block: bool = True):
        """Next task, or None when there will never be another (or we were told to stop).
        The caller must _release() every task it gets. While another worker still holds a task,
        an idle worker keeps waiting: that task comes back to the queue if its worker cannot
        open its connection, and someone has to be left to take it."""
        with self.cv:
            while True:
                if self.stop or self.cancel.is_set():
                    return None
                if self.q or self.big:
                    # Small files wait on round trips, big ones on bandwidth: sent side by side they
                    # hardly slow each other down. So one connection always has a big file (when
                    # there is one), and the rest join in once the small files are gone.
                    self.holding += 1
                    task = (self.big if self.big and not (self.big_busy and self.q) else self.q).popleft()
                    self.big_busy += self._is_big(task)
                    return task
                if self._deferred:
                    # files set aside while a conflict dialog was open
                    if not self._ask_lock.locked() or self._sticky:
                        self.holding += 1
                        task = self._deferred.popleft()
                        self.big_busy += self._is_big(task)
                        return task
                    if not block:
                        return None
                    self.cv.wait(0.1)
                    continue
                if not block or (self.scan_finished and self.holding == 0):
                    return None
                self.cv.wait(0.1)

    def _release(self, task):
        with self.cv:
            self.holding -= 1
            self.big_busy -= self._is_big(task)
            self.cv.notify_all()

    def _defer(self, task):
        with self.cv:
            self._deferred.append(task)
            self.cv.notify()

    def _requeue(self, task):
        with self.cv:
            self.q.appendleft(task)
            self.cv.notify()

    def _set_fatal(self, e: BaseException):
        with self.cv:
            if self.fatal is None:
                self.fatal = e
            self.stop = True
            self.cv.notify_all()

    def _count_conn_failure(self, e: BaseException, remaining_tasks_cb):
        """A file failed. Five dead-connection failures in a row stop the batch."""
        with self.cv:
            self.conn_fail = self.conn_fail + 1 if is_retryable(e, True) else 0
            if self.conn_fail < 5 or self.stop:
                return
            self.stop = True
            self.res.stopped_early = 'The connection to the server keeps dropping.'
            self.rep.log('Connection keeps failing - stopping. Use Retry failed once the server is reachable.')
            rest = list(self.q) + list(self.big)
            self.q.clear()
            self.big.clear()
            self.cv.notify_all()
        remaining_tasks_cb(rest)

    def _execute(self, scan: Optional[Callable], res):
        """Run `scan` (a generator function taking the scanner's connection or None) and the
        workers until everything is transferred. Blocks; returns when done / cancelled."""
        self.res = res
        n = self.workers
        threads = []
        solo = scan is not None and self.scan_needs_conn and n == 1
        self.prep_done = threading.Event()
        if scan is None:
            self.scan_finished = True

        def guard(fn):
            def run():
                try:
                    fn()
                except CancelledError:
                    self.cancel_hit = True
                    with self.cv:
                        self.cv.notify_all()
                except BaseException as e:
                    self._set_fatal(e)
            return run

        def start(fn, name):
            t = threading.Thread(target=guard(fn), daemon=True, name=name)
            t.start()
            threads.append(t)
        conns = [_Conn(self, i) for i in range(n)]
        if solo:
            start(lambda: self._worker(conns[0], scan, solo=True), 'moddrop-solo')
        elif scan is not None and self.scan_needs_conn:
            start(lambda: self._worker(conns[0], scan, scanner=True), 'moddrop-scan')
            for c in conns[1:]:
                start(lambda c=c: self._worker(c), f'moddrop-w{c.idx}')
        else:
            if scan is not None:
                start(lambda: self._scan_only(scan), 'moddrop-scan')
            for c in conns:
                start(lambda c=c: self._worker(c), f'moddrop-w{c.idx}')
        deadline = None
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.03)
            if self.cancel.is_set():
                self.cancel_hit = True
                if deadline is None:
                    deadline = time.time() + 1.5
                    with self.lk:
                        victims = list(self._conns)
                    for c in victims:
                        c.kill()
                elif time.time() > deadline:
                    break
        if self.cancel.is_set():
            self.cancel_hit = True
        if self.cancel_hit:
            for c in list(self._conns):
                c.kill()
        if self.fatal is not None and not self.cancel_hit:
            raise self.fatal
        if self.cancel_hit:
            res.cancelled = True
            self.rep.log('Cancelled by user.')
        else:
            # Nothing may be left behind unreported: a task still queued here was never done
            # (every connection that could take it had gone) - count it as failed, not as done.
            with self.cv:
                left = list(self.q) + list(self.big) + list(self._deferred)
                self.q.clear()
                self.big.clear()
                self._deferred.clear()
            left = [t for t in left if not isinstance(t, _DirTask)]
            if left:
                self.rep.log(f'{len(left)} file(s) were not attempted - no connection was left to take them. '
                             f'Use Retry failed.')
                self._not_attempted(left)
        res.junk_skipped = self.junk

    def _scan_only(self, scan):
        try:
            for _ in scan(None):
                if self.cancel.is_set():
                    raise CancelledError()
            self._scan_finish()
        except CancelledError:
            raise
        finally:
            with self.cv:
                self.scan_finished = True
                self.cv.notify_all()

    def _worker(self, conn: _Conn, scan=None, scanner: bool = False, solo: bool = False):
        idx = conn.idx
        gen = None
        counted = False
        try:
            if idx == 0:
                # the first connection must work, or there is nothing to do at all
                conn.retry('Connect', lambda: None)
                counted = True
                self._live(1)
                self._prep(conn)
                self.prep_done.set()
            if scan is not None and (scanner or solo):
                gen = scan(conn)
            if scanner:
                for _ in gen:
                    if self.cancel.is_set():
                        raise CancelledError()
                    if self.stop:
                        break
                gen = None
                self._scan_finish()
            if idx == 1 and self.scan_needs_conn and scan is not None:
                # connection 2 starts transferring while connection 1 is still scanning
                if not self._open_extra(conn, None):
                    return
                counted = True
                self._live(1)
            while True:
                if solo and gen is not None:
                    task = self._take(block=False)
                    if task is None:
                        if self.stop:
                            return
                        if self.cancel.is_set():
                            raise CancelledError()
                        try:
                            next(gen)
                        except StopIteration:
                            gen = None
                            self._scan_finish()
                        continue
                else:
                    task = self._take()
                    if task is None:
                        if self.cancel.is_set():
                            raise CancelledError()
                        return
                try:
                    if idx > 0 and not conn.connected:
                        if not self._open_extra(conn, task):
                            return
                        if not counted:
                            counted = True
                            self._live(1)
                    while not self.prep_done.wait(0.05):
                        if self.cancel.is_set():
                            raise CancelledError()
                        if self.stop:
                            return
                    self._process(conn, task)
                finally:
                    self._release(task)
        finally:
            if counted:
                self._live(-1)
            if scanner or solo:
                with self.cv:
                    self.scan_finished = True
                    self.cv.notify_all()
            if idx == 0 and not self.prep_done.is_set():
                self.prep_done.set()
            conn.close()

    def _live(self, delta: int):
        with self.lk:
            self.live += delta
            n = self.live
        self.rep.connections(n, self.workers)

    def _open_extra(self, conn: _Conn, task) -> bool:
        """Open connection #2, #3 ... for a worker that already holds a task. Servers with a login
        limit refuse the surplus: put the task back, log it once, and stop using this slot."""
        try:
            conn.ensure()
            return True
        except CancelledError:
            raise
        except Exception as e:
            if task is not None:
                self._requeue(task)
            with self.lk:
                first = not self._extra_refused
                self._extra_refused = True
            if first:
                self.rep.log(f'The server would not open another connection ({self._fe(e)}). '
                             f'Carrying on with fewer connections.')
            if conn.remote is not None:
                try:
                    conn.remote.close()
                except Exception:
                    pass
            return False

    def _prep(self, conn: _Conn):
        pass

    def _process(self, conn: _Conn, task):
        raise NotImplementedError

    def _not_attempted(self, tasks):
        raise NotImplementedError

    def _needs_exact_dates(self) -> bool:
        """Is the other side's exact date needed for a conflict? For "newer", always; for "ask",
        only until the user picks an answer "for all" (then no dialog will show the dates)."""
        if self._sticky:
            return self._sticky == 'newer'
        return self.conflict_mode in ('ask', 'newer')

    def _resolve_conflict(self, c: 'Conflict') -> str:
        """Decide what to do with an existing target: 'overwrite', 'skip' or 'rename'.
        Only the worker that hit the conflict waits (for the dialog); the others keep going."""
        mode = self._sticky or self.conflict_mode
        if mode == 'ask':
            if not self._ask_lock.acquire(blocking=False):
                if self._sticky:
                    mode = self._sticky
                else:
                    raise _Deferred()
            else:
                try:
                    if self._sticky:
                        mode = self._sticky
                    else:
                        if self.cancel.is_set():
                            raise CancelledError()
                        if self.on_conflict is None:
                            mode = 'overwrite'
                        else:
                            action, apply_all = self.on_conflict(c)
                            mode = action
                            if apply_all and action != 'cancel':
                                self._sticky = action
                finally:
                    self._ask_lock.release()
        if mode == 'cancel':
            self.cancel.set()
            raise CancelledError()
        if mode == 'newer':
            newer = c.src_mtime is not None and c.dst_mtime is not None and c.src_mtime > c.dst_mtime + MTIME_TOLERANCE
            mode = 'overwrite' if newer else 'skip'
        return mode if mode in ('overwrite', 'skip', 'rename') else 'overwrite'

    def _file_ok(self, rel: str, size: int, sent: int):
        with self.lk:
            self.inflight -= sent
            self.done_bytes += size
            self.files_done += 1
            self.conn_fail = 0
        self.rep.file_progress(rel, size, size)
        self._overall()

    def _file_failed(self, rel: str, size: int, sent: int):
        with self.lk:
            self.inflight -= sent
            self.done_bytes += size
            self.files_done += 1
        self._overall()


class Uploader(_Engine):
    """
    Uploads files and folders. Create one per run; call cancel.set() to stop.

    make_remote: callable returning a new, unconnected Remote (one per connection).
    confirm_delete: callable(list_of_(path,is_dir)) -> bool, only used with
                    sync+delete_extra. If missing, nothing is ever deleted.
    """
    scan_needs_conn = False
    big_lane = True

    def __init__(self, make_remote_fn: Callable[[], Remote], reporter: Optional[Reporter] = None,
                 cancel: Optional[threading.Event] = None, sync: bool = False, delete_extra: bool = False,
                 confirm_delete: Optional[Callable[[List[Tuple[str, bool]]], bool]] = None, retries: int = 3,
                 retry_delay: float = 1.0, host_desc: Tuple[str, int, str] = ('', 0, ''),
                 workers: int = DEFAULT_WORKERS, skip_junk: bool = True, conflict_mode: str = 'overwrite',
                 on_conflict: Optional[Callable[['Conflict'], Tuple[str, bool]]] = None,
                 safe_overwrite: bool = False):
        super().__init__(make_remote_fn, reporter, cancel, retries, retry_delay, host_desc, workers, skip_junk,
                         False, conflict_mode, on_conflict)
        # Safe overwrite: send each file under a temporary name and swap it in when complete, so a
        # cancel or a dropped link never leaves the server without the old file (slower: about two
        # more round trips per file that may already exist).
        self.safe_overwrite = safe_overwrite
        self.sync = sync
        self.delete_extra = delete_extra
        self.confirm_delete = confirm_delete
        self._listing_cache = {}
        self._list_lk = threading.Lock()
        self._list_locks = {}
        self._swaps = {}          # safe overwrite: target -> (backup, rel) while a swap is under way
        self._made = set()
        self._plan = Plan()
        self.remote_base = '/'

    # -- scanning ----------------------------------------------------------------------------
    def _scan_local(self, local_paths: List[str], remote_base: str, emit_file=None, emit_dir=None):
        plan = self._plan
        seen_dirs = set()
        skip = self._skip_junk

        def add_dir(rd):
            if rd not in seen_dirs and rd != remote_base:
                seen_dirs.add(rd)
                plan.dirs.append(rd)
                if emit_dir:
                    emit_dir(rd)
        for lp in local_paths:
            lp = os.path.abspath(lp)
            if os.path.isfile(lp):
                if _is_junk(os.path.basename(lp), skip):
                    self._note_junk(os.path.basename(lp))
                    continue
                st = os.stat(lp)
                t = FileTask(lp, rjoin(remote_base, os.path.basename(lp)), st.st_size, int(st.st_mtime),
                             os.path.basename(lp))
                plan.files.append(t)
                plan.total_bytes += st.st_size
                if emit_file:
                    emit_file(t)
                self._scan_tick(t.rel)
                yield None
            elif os.path.isdir(lp):
                top = os.path.basename(lp.rstrip('\\/')) or 'folder'
                rtop = rjoin(remote_base, top)
                plan.roots.append((lp, rtop))
                add_dir(rtop)
                with self.lk:
                    self.scan_folders += 1
                stack = [(lp, rtop, top)]
                while stack:
                    cur, rdir, rel = stack.pop()
                    if self.cancel.is_set():
                        raise CancelledError()
                    try:
                        with os.scandir(cur) as it:
                            entries = sorted(it, key=lambda e: e.name.lower())
                    except OSError as e:
                        self.rep.log(f'Could not read folder {cur}: {e}')
                        continue
                    subdirs = []
                    for e in entries:
                        if _is_junk(e.name, skip):
                            self._note_junk(e.name)
                            continue
                        try:
                            if e.is_dir(follow_symlinks=False):
                                subdirs.append(e)
                                continue
                            if not e.is_file():
                                continue
                            st = e.stat()
                        except OSError:
                            continue
                        t = FileTask(e.path, rjoin(rdir, e.name), st.st_size, int(st.st_mtime),
                                     rel + '/' + e.name)
                        plan.files.append(t)
                        plan.total_bytes += st.st_size
                        if emit_file:
                            emit_file(t)
                    for e in subdirs:
                        add_dir(rjoin(rdir, e.name))
                        with self.lk:
                            self.scan_folders += 1
                    for e in reversed(subdirs):
                        stack.append((e.path, rjoin(rdir, e.name), rel + '/' + e.name))
                    self._scan_tick(rel)
                    yield None

    def _emit_file(self, t: FileTask):
        self._found(t, t.size, t.rel)

    def _emit_dir(self, rdir: str):
        with self.cv:
            self.q.append(_DirTask(rdir))
            self.cv.notify()

    def _prep(self, conn: _Conn):
        base = self.remote_base
        try:
            conn.retry('Create base folder', lambda: conn.remote.makedirs(base))
        except CancelledError:
            raise
        except Exception as e:
            if is_fatal_connect_error(e):
                raise
            self.rep.log(f'Could not create/check {base}: {self._fe(e)}')
        with self.lk:
            self._made.update(('/', base))

    def _dir_lock(self, d: str) -> threading.Lock:
        with self.lk:
            return self._dir_locks.setdefault(d, threading.Lock())

    def _ensure_dir(self, conn: _Conn, d: str):
        """Make sure remote folder d exists (parents first). Each folder is made once, by
        whichever connection gets there first; MKD is tried straight away (no CWD check)."""
        d = norm_remote(d)
        if d in self._made:
            return
        with self._dir_lock(d):
            if d in self._made:
                return
            parent = posixpath.dirname(d)
            if parent and parent != d:
                self._ensure_dir(conn, parent)
            if self._lists_folders():
                # this mode lists folders anyway (to compare files), so the parent's listing
                # says whether d is already there - cheaper than a failing MKD (or two)
                e = self._listing(conn, parent).get(posixpath.basename(d))
                if e is not None and e.is_dir:
                    with self.lk:
                        self._made.add(d)
                    return

            def mk():
                try:
                    return conn.remote.mkdir(d) is not False
                except CancelledError:
                    raise
                except Exception:
                    if not conn.remote.is_dir(d):
                        raise
                    return False
            created = conn.retry(f'Create folder {d}', mk)
            with self.lk:
                self._made.add(d)
            if created:
                with self._list_lk:
                    self._listing_cache[d] = {}

    @staticmethod
    def _backup_name(remote: str) -> str:
        d, name = posixpath.split(remote)
        return rjoin(d, f'.{name}{SAFE_OLD_SUFFIX}')

    def _restore_swaps(self):
        """After the run: a safe-overwrite swap that was cut off (connection died, retries used
        up, Cancel) may have left the old file set aside and nothing under the real name. Put the
        old file back - on a fresh connection, the job's own may be dead."""
        with self.lk:
            todo = dict(self._swaps)
            self._swaps.clear()
        if not todo:
            return

        def work():
            r = None
            try:
                r = self.make_remote()
                r.connect()
                for target, (backup, rel) in todo.items():
                    try:
                        if r.stat(backup) is None:
                            continue
                        if r.stat(target) is None:
                            r.rename(backup, target)
                            self.rep.log(f'Put the old {rel} back (the new copy did not get into place).')
                        else:
                            r.remove(backup)
                    except Exception as e:
                        self.rep.log(f'Could not put the old {rel} back: {self._fe(e)} - it is on the server as '
                                     f'{posixpath.basename(backup)}.')
            except Exception as e:
                for target, (backup, rel) in todo.items():
                    self.rep.log(f'Could not check {rel} ({self._fe(e)}). If it is missing on the server, '
                                 f'the old copy is {backup}.')
            finally:
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass
        th = threading.Thread(target=work, daemon=True)
        th.start()
        th.join(20.0)

    def _upload_target(self, t: FileTask) -> str:
        """Where the bytes go: t.remote, or with safe overwrite a temporary name next to it - unless
        the folder's listing (already fetched) shows there is no file there to protect."""
        if not self.safe_overwrite:
            return t.remote
        d, name = posixpath.split(t.remote)
        with self._list_lk:
            listing = self._listing_cache.get(d)
        if listing is not None and name not in listing:
            return t.remote
        return rjoin(d, f'.{name}{SAFE_SUFFIX}')

    def _lists_folders(self) -> bool:
        """Will files be checked against the server's folder listings in this run?"""
        return self.sync or self.resume or self.conflict_mode != 'overwrite' or bool(self._sticky)

    def _listing(self, conn: _Conn, rdir: str) -> Dict[str, RemoteEntry]:
        """The server's listing of rdir, fetched once per folder. Only "no such folder" counts as
        empty: a dropped connection or timeout is raised (so the caller's retry reconnects)
        instead of being cached as an empty folder, which would make sync re-upload everything
        in it and let "skip"/"ask" overwrite files without asking. Each folder has its own lock,
        so connections listing different folders don't wait for each other."""
        with self._list_lk:
            cached = self._listing_cache.get(rdir)
            if cached is not None:
                return cached
            lock = self._list_locks.setdefault(rdir, threading.Lock())
        with lock:
            with self._list_lk:
                cached = self._listing_cache.get(rdir)
            if cached is not None:
                return cached
            try:
                entries = conn.remote.listdir(rdir)
            except ftplib.error_perm:
                entries = []          # 5xx: the folder is not there (or not listable)
            except OSError as e:
                if not isinstance(e, FileNotFoundError) and getattr(e, 'errno', None) != errno.ENOENT:
                    raise
                entries = []
            listing = {e.name: e for e in entries}
            with self._list_lk:
                return self._listing_cache.setdefault(rdir, listing)

    def _unchanged(self, conn: _Conn, t: FileTask) -> bool:
        entry = self._listing(conn, posixpath.dirname(t.remote)).get(posixpath.basename(t.remote))
        if entry is None or entry.is_dir or entry.size != t.size:
            return False
        rm = entry.mtime
        if rm is None:
            # LIST-only FTP: the size is already known from the listing, so only the date is
            # missing - one MDTM, not stat()'s CWD + SIZE + MDTM
            pm = getattr(conn.remote, 'precise_mtime', None)
            if pm is not None:
                rm = pm(t.remote)
            else:
                st = conn.remote.stat(t.remote)
                rm = st.mtime if st else None
        if rm is None:
            return False
        if abs(rm - t.mtime) <= MTIME_TOLERANCE:
            return True
        return not conn.remote.preserves_mtime and rm >= t.mtime - MTIME_TOLERANCE

    # -- running -----------------------------------------------------------------------------
    def run(self, local_paths: List[str], remote_base: str) -> Result:
        res = Result()
        self._reset()
        self._listing_cache.clear()
        self._made = set()
        self._plan = Plan()
        self.remote_base = norm_remote(remote_base)
        base = self.remote_base
        self.rep.log(f'Uploading to {base} with up to {self.workers} connection(s); files start as soon as they are found.')
        self._finish(self._run_scan(local_paths, base, res), res)
        return res

    def _run_scan(self, local_paths, base, res):
        self._execute(lambda conn: self._scan_local(local_paths, base, self._emit_file, self._emit_dir), res)
        return True

    def retry_failed(self, res: Result, remote_base: str = '/') -> Result:
        """Run again ONLY the files that failed last time (nothing else is touched)."""
        new = Result()
        self._reset()
        self._listing_cache.clear()
        self._made = set()
        self._plan = Plan()
        self.remote_base = norm_remote(remote_base)
        saved, self.sync = self.sync, False
        saved_mode, self.conflict_mode = self.conflict_mode, 'overwrite'
        try:
            for t in res.failed_tasks:
                self._found(t, t.size, t.rel)
            self.scan_finished = True
            self._execute(None, new)
        finally:
            self.sync = saved
            self.conflict_mode = saved_mode
        self._finish(False, new)
        return new

    def run_plan(self, plan: Plan, remote_base: str) -> Result:
        """Upload an already-built Plan (kept for tools/tests)."""
        res = Result()
        self._reset()
        self._made = set()
        self._plan = plan
        self.remote_base = norm_remote(remote_base)

        def scan(conn):
            for d in plan.dirs:
                self._emit_dir(d)
            for t in plan.files:
                self._found(t, t.size, t.rel)
            return iter(())
        self._execute(scan, res)
        self._finish(True, res)
        return res

    def _finish(self, allow_delete: bool, res: Result):
        self._restore_swaps()
        if res.cancelled:
            self._cleanup_partials()
        elif allow_delete and self.sync and self.delete_extra and self._plan.roots and not res.stopped_early:
            self._plan.dirs.sort(key=lambda d: (d.count('/'), d))
            self._delete_extras(self._plan, res)
        self.rep.log('Done: ' + res.summary())

    def _process(self, conn: _Conn, t):
        res = self.res
        if isinstance(t, _DirTask):
            try:
                self._ensure_dir(conn, t.remote)
            except CancelledError:
                raise
            except Exception as e:
                if is_fatal_connect_error(e):
                    raise
                self.rep.log(f'Could not create folder {t.remote}: {self._fe(e)}')
            return
        sent = [0]
        started = [False]
        reached = [False]   # bytes of this file reached the server in an earlier attempt of this run
        try:
            if not self.sync and (self.conflict_mode != 'overwrite' or self._sticky):
                if self._upload_conflict(conn, t) == 'skip':
                    with self.lk:
                        res.skipped.append(t.rel)
                    self.rep.log(f'SKIP (already on the server) {t.rel}')
                    self.rep.file_event(t.rel, 'skipped', t.size)
                    self._file_ok(t.rel, t.size, 0)
                    return
            if (self.sync or self.resume) and conn.retry('Check ' + t.rel, lambda: self._unchanged(conn, t)):
                with self.lk:
                    res.skipped.append(t.rel)
                self.rep.log(f'SKIP (unchanged) {t.rel}')
                self.rep.file_event(t.rel, 'skipped', t.size)
                self._file_ok(t.rel, t.size, 0)
                return

            def progress(n):
                if n > 0:
                    reached[0] = True
                with self.lk:
                    add = min(n, max(0, t.size - sent[0]))
                    sent[0] += add
                    self.inflight += add
                    cur = sent[0]
                self.rep.file_progress(t.rel, cur, t.size)
                self._overall()
            tries = [0]

            def do_upload():
                with self.lk:
                    self.inflight -= sent[0]
                    sent[0] = 0
                self.rep.file_progress(t.rel, 0, t.size)
                self._ensure_dir(conn, posixpath.dirname(t.remote))
                # A retry after a dropped link continues the half-sent file - but only if some of it
                # got there (otherwise whatever has that name on the server is an older file).
                # A resumed job continues a partial copy left by the last run; a full-size copy
                # that the unchanged-check above did not accept is an old version: send it again.
                # The remote side also checks the bytes before continuing.
                retry = tries[0] > 0 and reached[0]
                tries[0] += 1
                started[0] = True
                dest = target[0]
                if retry or self.resume:
                    conn.remote.upload(t.local, dest, progress, self.cancel, resume=True,
                                       allow_complete=retry)
                else:
                    conn.remote.upload(t.local, dest, progress, self.cancel)
                if dest != t.remote:
                    # complete on the server: only now does it replace the old file
                    backup = self._backup_name(t.remote)
                    with self.lk:
                        self._swaps[t.remote] = (backup, t.rel)
                    conn.remote.replace(dest, t.remote, backup)
                    with self.lk:
                        self._swaps.pop(t.remote, None)
                    if tries[0] > 1:
                        # an earlier attempt may have set the old file aside and died
                        try:
                            conn.remote.remove(backup)
                        except Exception:
                            pass
                self._finish_file(conn, t)
            target = [self._upload_target(t)]
            self.rep.log(f'Uploading {t.rel} ({human_size(t.size)})')
            self.rep.file_event(t.rel, 'start', t.size)
            conn.retry('Upload ' + t.rel, do_upload)
            with self.lk:
                res.uploaded.append(t.rel)
                res.bytes_sent += t.size
            self.rep.file_event(t.rel, 'done', t.size)
            self._file_ok(t.rel, t.size, sent[0])
        except _Deferred:
            self._defer(t)
        except CancelledError:
            if started[0]:
                # with safe overwrite only the temporary copy is cleaned up - the old file stays
                part = t if target[0] == t.remote else dataclasses.replace(t, remote=target[0])
                with self.lk:
                    self._partials.append(part)
            raise
        except Exception as e:
            if is_fatal_connect_error(e):
                raise
            msg = self._fe(e)
            with self.lk:
                res.failed.append((t.rel, msg))
                res.failed_tasks.append(t)
            self.rep.log(f'FAILED {t.rel}: {msg}')
            self.rep.file_event(t.rel, 'failed', t.size)
            self._file_failed(t.rel, t.size, sent[0])
            self._count_conn_failure(e, self._not_attempted)

    def _upload_conflict(self, conn: _Conn, t: FileTask) -> str:
        """Is the target already on the server? Answered from the (cached, one-per-folder)
        listing - a folder we created ourselves is known to be empty, so no listing at all.
        Returns 'overwrite' or 'skip'; for 'rename' the task gets a free name."""
        rdir = posixpath.dirname(t.remote)
        conn.retry('Prepare ' + rdir, lambda: self._ensure_dir(conn, rdir))
        listing = conn.retry('List ' + rdir, lambda: self._listing(conn, rdir))
        entry = listing.get(posixpath.basename(t.remote))
        if entry is None or entry.is_dir:
            return 'overwrite'
        dst_mtime = entry.mtime
        pm = getattr(conn.remote, 'precise_mtime', None)
        if pm is not None and self._needs_exact_dates():
            exact = conn.retry('Date of ' + t.rel, lambda: pm(t.remote))
            if exact is not None:
                dst_mtime = exact
        act = self._resolve_conflict(Conflict('upload', t.rel, t.size, t.mtime, entry.size, dst_mtime))
        if act == 'rename':
            new = _unique_name(posixpath.basename(t.remote), lambda n: n in listing)
            self.rep.log(f'Keeping both: {t.rel} -> {new}')
            t.remote = rjoin(rdir, new)
            with self._list_lk:
                listing[new] = RemoteEntry(new, False, t.size, None)
            return 'overwrite'
        return act

    def _not_attempted(self, tasks):
        res = self.res
        for t in tasks:
            if not isinstance(t, FileTask):
                continue
            with self.lk:
                res.failed.append((t.rel, 'Not attempted (connection lost)'))
                res.failed_tasks.append(t)
                self.files_done += 1
                self.done_bytes += t.size
        self._overall()

    def _finish_file(self, conn: _Conn, t: FileTask):
        """After an upload: keep the file's date where the server supports it. (An FTP upload
        is already confirmed by the server's '226 transfer complete' and the byte count, so there
        is no extra SIZE round trip; SFTP gets a size check, which is one cheap packet.)"""
        r = conn.remote

        def date_failed(e: BaseException, rel=t.rel):
            if _mtime_unsupported(e):
                if not getattr(r, 'mtime_unsupported', False):
                    self.rep.log(f'The server cannot set file dates ({e}); sync will compare sizes and '
                                 f'upload times instead.')
                r.preserves_mtime = False
                r.mtime_unsupported = True
            else:
                # a one-off (dropped link, a locked file): this file keeps the upload time,
                # the next ones still get their dates
                self.rep.log(f'Could not set the date of {rel}: {e}')
        if getattr(r, 'preserves_mtime', True) and not getattr(r, 'mtime_unsupported', False):
            later = getattr(r, 'set_mtime_later', None)
            try:
                if later is None or not later(t.remote, t.mtime, date_failed):
                    r.set_mtime(t.remote, t.mtime)
            except CancelledError:
                raise
            except Exception as e:
                date_failed(e)
        mt = None
        if not hasattr(r, 'file_size'):
            st = r.stat(t.remote)
            mt = st.mtime if st else None
            if st is not None and not st.is_dir and st.size != t.size:
                raise IOError(f'Size mismatch after upload of {t.remote} ({st.size} on server, {t.size} here)')
        if self.sync:
            with self._list_lk:
                d = self._listing_cache.get(posixpath.dirname(t.remote))
                if d is not None:
                    d[posixpath.basename(t.remote)] = RemoteEntry(posixpath.basename(t.remote), False, t.size, mt)

    def _cleanup_partials(self):
        """Best effort after Cancel: remove half-uploaded files (on a fresh connection - the old
        ones were cut mid-transfer and must not be reused)."""
        todo = list(self._partials)
        if not todo:
            return

        def work():
            r = None
            try:
                r = self.make_remote()
                r.connect()
                for t in todo:
                    try:
                        st = r.stat(t.remote)
                        if st is not None and not st.is_dir and st.size != t.size:
                            r.remove(t.remote)
                            self.rep.log(f'Removed partial file {t.rel}')
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass
        th = threading.Thread(target=work, daemon=True)
        th.start()
        th.join(6.0)

    # -- delete extras -----------------------------------------------------------------------
    def find_extraneous(self, plan: Plan, remote: Optional[Remote] = None) -> List[Tuple[str, bool]]:
        """Remote files/dirs inside uploaded folders that are not in the plan."""
        remote = remote or self._aux.remote
        wanted_files = {t.remote for t in plan.files}
        wanted_dirs = set(plan.dirs)
        extras = []

        def walk(rdir):
            try:
                entries = remote.listdir(rdir)
            except Exception:
                return
            for e in sorted(entries, key=lambda x: x.name):
                p = rjoin(rdir, e.name)
                if e.is_dir:
                    if p in wanted_dirs:
                        walk(p)
                    else:
                        collect_all(p)
                elif p not in wanted_files:
                    extras.append((p, False))

        def collect_all(rdir):
            for e in remote.listdir(rdir):
                p = rjoin(rdir, e.name)
                if e.is_dir:
                    collect_all(p)
                else:
                    extras.append((p, False))
            extras.append((rdir, True))
        for _, rroot in plan.roots:
            walk(rroot)
        return extras

    def _delete_extras(self, plan: Plan, res: Result):
        self.rep.log('Looking for files on the server that are not on your PC...')
        conn = self._aux = _Conn(self, 98)
        try:
            self._delete_extras_with(conn, plan, res)
        except CancelledError:
            res.cancelled = True
            self.rep.log('Cancelled by user.')
        finally:
            conn.close()

    def _delete_extras_with(self, conn: _Conn, plan: Plan, res: Result):
        extras = conn.retry('Scan server', lambda: self.find_extraneous(plan, conn.remote))
        if not extras:
            self.rep.log('Nothing to delete.')
            return
        if self.confirm_delete is None or not self.confirm_delete(extras):
            self.rep.log(f'Delete skipped ({len(extras)} item(s) left on the server).')
            return
        files = [p for p, d in extras if not d]
        dirs = sorted((p for p, d in extras if d), key=lambda p: -p.count('/'))
        for p in files:
            if self.cancel.is_set():
                raise CancelledError()
            try:
                conn.retry('Delete ' + p, lambda p=p: conn.remote.remove(p))
                res.deleted.append(p)
                self.rep.log(f'DELETED {p}')
            except CancelledError:
                raise
            except Exception as e:
                res.failed.append((p, self._fe(e)))
                self.rep.log(f'FAILED to delete {p}: {self._fe(e)}')
        for p in dirs:
            try:
                conn.retry('Delete folder ' + p, lambda p=p: conn.remote.rmdir(p))
                res.deleted.append(p + '/')
                self.rep.log(f'DELETED folder {p}')
            except CancelledError:
                raise
            except Exception as e:
                self.rep.log(f'Could not remove folder {p}: {self._fe(e)}')


def delete_tree(remote: Remote, path: str, cancel: Optional[threading.Event] = None,
                log: Callable[[str], None] = lambda m: None, is_dir: Optional[bool] = None) -> int:
    """Delete a remote file or folder (recursively). Returns number of items removed.
    `is_dir`: already known (from a listing) - saves asking the server what it is, which on
    FTP costs CWD + SIZE + MDTM for every single file."""
    path = norm_remote(path)
    if is_dir is None:
        st = remote.stat(path)
        if st is None:
            return 0
        is_dir = st.is_dir
    if not is_dir:
        remote.remove(path)
        log(f'DELETED {path}')
        return 1
    count = 0
    for e in remote.listdir(path):
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        count += delete_tree(remote, rjoin(path, e.name), cancel, log, e.is_dir)
    remote.rmdir(path)
    log(f'DELETED folder {path}')
    return count + 1


@dataclass
class DeleteResult:
    deleted: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False

    def summary(self) -> str:
        s = f'{self.deleted} item(s) deleted'
        if self.failed:
            s += f', {len(self.failed)} could not be deleted'
        if self.cancelled:
            s += ' (cancelled)'
        return s


def delete_many(make_remote: Callable[[], Remote], items: List[Tuple[str, bool]],
                reporter: Optional[Reporter] = None, cancel: Optional[threading.Event] = None,
                workers: int = DEFAULT_WORKERS, retries: int = 3,
                host_desc: Tuple[str, int, str] = ('', 0, '')) -> DeleteResult:
    """Delete server files and folders (with everything inside) on several connections at once.

    items: (path, is_dir). Folders are listed (on any free connection, as they are found), every
    file is deleted on whichever connection is free, and the emptied folders are removed last,
    deepest first, a whole level at a time. A refused extra login just means fewer connections;
    a dropped connection is reopened and the step retried."""
    rep = reporter or Reporter()
    cancel = cancel or threading.Event()
    res = DeleteResult()
    cv = threading.Condition()
    q = collections.deque()
    dirs = []
    n_workers = max(1, min(MAX_WORKERS, int(workers)))
    # 'connecting': workers still logging in - the others wait for them before deciding the queue
    # is finished (a slow first login must not leave the work undone)
    state = {'found': 0, 'done': 0, 'holding': 0, 'listing': 0, 'fatal': None, 'connecting': n_workers}
    t_report = [0.0]
    for path, is_dir in items:
        path = norm_remote(path)
        if is_dir:
            q.append(('list', path))
            dirs.append(path)
            state['listing'] += 1
        else:
            q.append(('del', path))
            state['found'] += 1

    def report(force=False):
        now = time.time()
        if force or now - t_report[0] > 0.1:
            t_report[0] = now
            rep.delete_progress(state['done'], state['found'], state['listing'] > 0)

    def fe(e):
        return friendly_error(e, *host_desc)

    def attempt(r, fn):
        tries = 0
        while True:
            try:
                if not r.connected:
                    r.connect()
                return fn()
            except CancelledError:
                raise
            except Exception as e:
                if cancel.is_set():
                    raise CancelledError()
                if not is_retryable(e, True) or tries >= retries:
                    raise
                tries += 1
                try:
                    r.close()
                except Exception:
                    pass
                time.sleep(min(5.0, 0.5 * 2 ** tries))

    def take():
        with cv:
            while True:
                if cancel.is_set() or state['fatal'] is not None:
                    return None
                if q:
                    state['holding'] += 1
                    return q.popleft()
                if state['holding'] == 0 and state['connecting'] == 0:
                    return None
                cv.wait(0.1)

    def worker(idx, r, out):
        try:
            try:
                # log in: the first connection retries a dropped login; an extra one that the
                # server refuses just drops out (fewer connections)
                if idx == 0:
                    attempt(r, lambda: None)
                else:
                    r.connect()
            except CancelledError:
                return
            except Exception as e:
                with cv:
                    state['login_error'] = e
                    if is_fatal_connect_error(e):   # wrong password, unknown host ...
                        state['fatal'] = state['fatal'] or e
                return
            else:
                with cv:
                    out.append(r)
                    live = len(out)
                rep.connections(live, n_workers)
            finally:
                with cv:
                    state['connecting'] -= 1
                    cv.notify_all()
            while True:
                task = take()
                if task is None:
                    return
                kind, path = task
                try:
                    if kind == 'list':
                        entries = attempt(r, lambda: r.listdir(path))
                        with cv:
                            for e in entries:
                                child = rjoin(path, e.name)
                                if e.is_dir:
                                    dirs.append(child)
                                    q.append(('list', child))
                                    state['listing'] += 1
                                else:
                                    q.append(('del', child))
                                    state['found'] += 1
                            state['listing'] -= 1
                    else:
                        attempt(r, lambda: r.remove(path))
                        rep.log(f'DELETED {path}')
                        with cv:
                            state['done'] += 1
                            res.deleted += 1
                except CancelledError:
                    return
                except Exception as e:
                    if is_fatal_connect_error(e):
                        with cv:
                            state['fatal'] = state['fatal'] or e
                        return
                    msg = fe(e)
                    rep.log(f'Could not delete {path}: {msg}')
                    with cv:
                        res.failed.append((path, msg))
                        if kind == 'list':
                            state['listing'] -= 1
                            # a folder that could not be listed cannot be emptied: keep it
                            dirs[:] = [d for d in dirs if d != path and not d.startswith(path + '/')]
                        else:
                            state['done'] += 1
                finally:
                    with cv:
                        state['holding'] -= 1
                        cv.notify_all()
                    report()
        except Exception as e:
            with cv:
                state['fatal'] = state['fatal'] or e
                cv.notify_all()

    remotes = []
    threads = []
    for i in range(n_workers):
        th_ = threading.Thread(target=worker, args=(i, make_remote(), remotes), daemon=True,
                               name=f'maddrop-del{i}')
        th_.start()
        threads.append(th_)
    try:
        for th_ in threads:
            while th_.is_alive():
                th_.join(0.1)
                if cancel.is_set():
                    for r in list(remotes):
                        r.kill()
        if state['fatal'] is not None and not cancel.is_set():
            raise state['fatal']
        if not remotes and not cancel.is_set():
            raise state.get('login_error') or ConnectionError('Could not connect to the server.')
        if cancel.is_set():
            res.cancelled = True
            return res
        # the folders, now empty: deepest first, each level spread over the connections
        failed_paths = {p for p, _ in res.failed}
        pool = [r for r in remotes if r.connected] or remotes[:1]
        levels = collections.defaultdict(list)
        for d in dirs:
            if not any(f == d or f.startswith(d + '/') for f in failed_paths):
                levels[d.count('/')].append(d)
        for depth in sorted(levels, reverse=True):
            todo = collections.deque(levels[depth])
            lk = threading.Lock()

            def rmd_worker(r):
                while not cancel.is_set():
                    with lk:
                        if not todo:
                            return
                        d = todo.popleft()
                    try:
                        attempt(r, lambda: r.rmdir(d))
                        rep.log(f'DELETED folder {d}')
                        with lk:
                            res.deleted += 1
                    except CancelledError:
                        return
                    except Exception as e:
                        with lk:
                            res.failed.append((d + '/', fe(e)))
            ts = [threading.Thread(target=rmd_worker, args=(r,), daemon=True) for r in pool]
            for t_ in ts:
                t_.start()
            for t_ in ts:
                t_.join()
        if cancel.is_set():
            res.cancelled = True
        report(force=True)
        return res
    finally:
        for r in remotes:
            try:
                r.close()
            except Exception:
                pass


# -------------------------------------------------------------------------------- download
@dataclass
class DownTask:
    remote: str
    local: str
    size: int
    rel: str
    mtime: Optional[int] = None


@dataclass
class DownResult:
    downloaded: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    failed_tasks: List[DownTask] = field(default_factory=list)
    cancelled: bool = False
    stopped_early: str = ''
    bytes_done: int = 0
    folders: int = 0
    junk_skipped: int = 0
    skipped: List[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f'{len(self.downloaded)} downloaded']
        if self.skipped:
            parts.append(f'{len(self.skipped)} skipped (already there)')
        if self.junk_skipped:
            parts.append(f'{self.junk_skipped} junk item(s) left out')
        if self.failed:
            parts.append(f'{len(self.failed)} FAILED')
        if self.cancelled:
            parts.append('CANCELLED')
        return ', '.join(parts)


class Downloader(_Engine):
    """
    Downloads any mix of files and folders (folders recursively). The folder walk and the
    transfers run at the same time: files start downloading as soon as they are listed.

    items: list of (remote_path, is_dir or None, size).  is_dir is a hint from the
    folder listing the user was looking at; None means "find out".
    """
    scan_needs_conn = True

    def __init__(self, make_remote_fn, reporter=None, cancel=None, retries=3, retry_delay=1.0,
                 host_desc=('', 0, ''), workers: int = DEFAULT_WORKERS, skip_junk: bool = True,
                 keep_open: bool = False, conflict_mode: str = 'overwrite', on_conflict=None):
        super().__init__(make_remote_fn, reporter, cancel, retries, retry_delay, host_desc, workers, skip_junk,
                         keep_open, conflict_mode, on_conflict)

    def _queue_dir(self, rpath: str, lpath: str, rel: str):
        """A server folder to list: goes to the FRONT of the queue, so whichever connection is free
        next lists it. (One connection walking the whole tree alone kept the others waiting: every
        folder costs three round trips.)"""
        with self.cv:
            self.lists_open += 1
            self.q.appendleft(_ListTask(rpath, lpath, rel))
            self.cv.notify()

    def _scan_finish(self):
        """The scan is over when the chosen items are all queued AND no folder is left to list."""
        with self.cv:
            self.roots_done = True
            if self.lists_open or self.scan_finished:
                return
        super()._scan_finish()

    def _list_dir(self, conn: _Conn, d: _ListTask):
        """List one server folder: queue its files, and its subfolders for listing."""
        res = self.res
        rp, lp, rl = d.remote, d.local, d.rel
        try:
            os.makedirs(lp, exist_ok=True)
        except OSError as e:
            with self.lk:
                res.failed.append((rl + '/', f'Could not create the folder {lp}: {e}'))
            return
        with self.lk:
            res.folders += 1
            self.scan_folders += 1
        self._scan_tick(rl, force=False)
        try:
            entries = conn.retry('List ' + rp, lambda: conn.remote.listdir(rp))
        except CancelledError:
            raise
        except Exception as e:
            if is_fatal_connect_error(e):
                raise
            msg = self._fe(e)
            with self.lk:
                res.failed.append((rl + '/', msg))
            self.rep.log(f'FAILED to list folder {rp}: {msg}')
            return
        subdirs = []
        for e in sorted(entries, key=lambda x: x.name.lower()):
            if _is_junk(e.name, self._skip_junk):
                self._note_junk(e.name)
                continue
            if e.is_dir:
                subdirs.append(e)
            else:
                t = DownTask(rjoin(rp, e.name), os.path.join(lp, local_name(e.name)), e.size or 0, rl + '/' + e.name,
                             e.mtime)
                self._found(t, t.size, t.rel)
        for e in reversed(subdirs):
            self._queue_dir(rjoin(rp, e.name), os.path.join(lp, local_name(e.name)), rl + '/' + e.name)
        self._scan_tick(rl)

    def _scan_items(self, conn: _Conn, items, local_dir: str):
        res = self.res
        for item in items:
            rpath, is_dir, size = item[0], item[1], item[2]
            mt = item[3] if len(item) > 3 else None
            rpath = norm_remote(rpath)
            name = posixpath.basename(rpath) or 'server_root'
            if is_dir is None:
                st = conn.retry('Check ' + rpath, lambda rpath=rpath: conn.remote.stat(rpath))
                if st is None:
                    with self.lk:
                        res.failed.append((name, f'{rpath} does not exist on the server.'))
                    self.rep.log(f'FAILED {rpath}: does not exist on the server.')
                    continue
                is_dir, size = st.is_dir, st.size
            if is_dir:
                self._queue_dir(rpath, os.path.join(local_dir, local_name(name)), name)
                yield None
            else:
                t = DownTask(rpath, os.path.join(local_dir, local_name(name)), size or 0, name, mt)
                self._found(t, t.size, t.rel)
                self._scan_tick(name)
                yield None

    def run(self, items, local_dir: str) -> DownResult:
        res = DownResult()
        self._reset()
        self.rep.log(f'Downloading with up to {self.workers} connection(s); files start as soon as they are listed.')
        try:
            self._execute(lambda conn: self._scan_items(conn, items, local_dir), res)
        finally:
            pass
        self.rep.log('Done: ' + res.summary())
        return res

    def retry_failed(self, res: DownResult) -> DownResult:
        """Run again only the files that failed last time."""
        new = DownResult()
        self._reset()
        saved_mode, self.conflict_mode = self.conflict_mode, 'overwrite'
        for t in res.failed_tasks:
            self._found(t, t.size, t.rel)
        self.scan_finished = True
        try:
            self._execute(None, new)
        finally:
            self.conflict_mode = saved_mode
        self.rep.log('Done: ' + new.summary())
        return new

    def run_tasks(self, tasks: List['DownTask']) -> DownResult:
        """Download an explicit list of files (used by folder sync). Existing files are replaced."""
        new = DownResult()
        self._reset()
        saved_mode, self.conflict_mode = self.conflict_mode, 'overwrite'
        for t in tasks:
            self._found(t, t.size, t.rel)
        self.scan_finished = True
        try:
            self._execute(None, new)
        finally:
            self.conflict_mode = saved_mode
        self.rep.log('Done: ' + new.summary())
        return new

    @staticmethod
    def _stamp(t: DownTask):
        """Give the downloaded file the server's modified time (when the listing had an exact one),
        so Compare, Sync and a resumed job can tell it is the same file."""
        if t.mtime:
            try:
                os.utime(t.local, (t.mtime, t.mtime))
            except OSError:
                pass

    @staticmethod
    def _already_here(t: DownTask) -> bool:
        """Resumed job: is this file already on the PC? Same size AND the server's date (which a
        finished download is stamped with). Without a server date it cannot be told apart from
        an older local copy of the same size, so it is fetched again."""
        try:
            st = os.stat(t.local)
        except OSError:
            return False
        if not os.path.isfile(t.local) or not t.size or st.st_size != t.size or not t.mtime:
            return False
        return abs(int(st.st_mtime) - t.mtime) <= MTIME_TOLERANCE

    def _process(self, conn: _Conn, t):
        if isinstance(t, _ListTask):
            self._list_dir(conn, t)
            with self.lk:
                self.lists_open -= 1
                last = self.lists_open == 0 and self.roots_done
            if last:
                self._scan_finish()
            return
        res = self.res
        got = [0]
        try:
            if self.resume and self._already_here(t):
                with self.lk:
                    res.skipped.append(t.rel)
                self.rep.log(f'SKIP (already complete) {t.rel}')
                self.rep.file_event(t.rel, 'skipped', t.size)
                self._file_ok(t.rel, t.size, 0)
                return
            if os.path.isfile(t.local) and (self.conflict_mode != 'overwrite' or self._sticky):
                st = os.stat(t.local)
                src_mtime = t.mtime
                pm = getattr(conn.remote, 'precise_mtime', None)
                if pm is not None and self._needs_exact_dates():
                    exact = conn.retry('Date of ' + t.rel, lambda: pm(t.remote))
                    if exact is not None:
                        src_mtime = exact
                act = self._resolve_conflict(Conflict('download', t.rel, t.size, src_mtime, st.st_size,
                                                      int(st.st_mtime)))
                if act == 'skip':
                    with self.lk:
                        res.skipped.append(t.rel)
                    self.rep.log(f'SKIP (already on the PC) {t.rel}')
                    self.rep.file_event(t.rel, 'skipped', t.size)
                    self._file_ok(t.rel, t.size, 0)
                    return
                if act == 'rename':
                    d, n = os.path.split(t.local)
                    new = _unique_name(n, lambda x: os.path.exists(os.path.join(d, x)))
                    self.rep.log(f'Keeping both: {t.rel} -> {new}')
                    t.local = os.path.join(d, new)

            def progress(n):
                with self.lk:
                    add = min(n, max(0, t.size - got[0])) if t.size else n
                    got[0] += n
                    self.inflight += add
                    if t.size and got[0] > t.size:
                        self.bytes_total += 0
                    shown = min(got[0], t.size) if t.size else got[0]
                self.rep.file_progress(t.rel, shown, t.size or got[0])
                self._overall()

            def do_download():
                with self.lk:
                    self.inflight -= min(got[0], t.size) if t.size else got[0]
                    got[0] = 0
                self.rep.file_progress(t.rel, 0, t.size)
                if self._segmented(conn, t, progress):
                    return
                conn.remote.download(t.remote, t.local, progress, self.cancel,
                                     expect=(t.size, t.mtime) if t.size else None)
            self.rep.log(f'Downloading {t.rel} ({human_size(t.size)})')
            self.rep.file_event(t.rel, 'start', t.size)
            conn.retry('Download ' + t.rel, do_download)
            self._stamp(t)
            with self.lk:
                res.downloaded.append(t.rel)
                res.bytes_done += max(t.size, got[0])
                if got[0] > t.size:
                    self.bytes_total += got[0] - t.size
            self.rep.file_event(t.rel, 'done', t.size)
            self._file_ok(t.rel, max(t.size, got[0]), min(got[0], t.size) if t.size else got[0])
        except _Deferred:
            self._defer(t)
        except CancelledError:
            raise
        except Exception as e:
            if is_fatal_connect_error(e):
                raise
            # the listing called it a file but the server says it is a folder
            if isinstance(e, ftplib.error_perm) and self._is_folder(conn, t.remote):
                self.rep.log(f'{t.remote} is a folder, not a file - downloading its contents.')
                with self.lk:
                    self.inflight -= min(got[0], t.size) if t.size else got[0]
                    self.files_total -= 1
                    self.bytes_total -= t.size
                    self.scan_files -= 1
                self.rep.file_event(t.rel, 'skipped', 0)
                self._queue_dir(t.remote, t.local, t.rel)
                return
            msg = self._fe(e)
            with self.lk:
                res.failed.append((t.rel, msg))
                res.failed_tasks.append(t)
            self.rep.log(f'FAILED {t.rel}: {msg}')
            self.rep.file_event(t.rel, 'failed', t.size)
            self._file_failed(t.rel, t.size, min(got[0], t.size) if t.size else got[0])
            self._count_conn_failure(e, self._not_attempted)

    def _not_attempted(self, tasks):
        res = self.res
        for t in tasks:
            if isinstance(t, _ListTask):
                with self.lk:
                    res.failed.append((t.rel + '/', 'Not attempted (connection lost)'))
                continue
            with self.lk:
                res.failed.append((t.rel, 'Not attempted (connection lost)'))
                res.failed_tasks.append(t)
                self.files_done += 1
                self.done_bytes += t.size
        self._overall()

    def _segmented(self, conn: _Conn, t: DownTask, progress) -> bool:
        """A big file and connections to spare (nothing else waiting): fetch it as up to
        SEGMENTS_MAX ranges at once, each on its own connection, straight into place in the
        .part file. Returns False (and does nothing) when it does not apply."""
        if t.size < SEGMENT_MIN or self.workers < 2 or self._extra_refused:
            return False
        tmp = t.local + '.part'
        with self.lk:
            spare = min(SEGMENTS_MAX, self.workers) - self.live
            if self.q or not self.scan_finished or spare < 1 or os.path.exists(tmp):
                return False
        parts = spare + 1
        span = -(-t.size // parts)
        span = -(-span // CHUNK) * CHUNK
        ranges = collections.deque((o, min(span, t.size - o)) for o in range(0, t.size, span))
        # the main connection takes the LAST range so it reads to the end of the file and stays usable
        last = ranges.pop()
        os.makedirs(os.path.dirname(os.path.abspath(t.local)), exist_ok=True)
        with open(tmp, 'wb') as fh:
            fh.truncate(t.size)
        lock = threading.Lock()
        errors = []
        extras = [_Conn(self, self.workers + i) for i in range(spare)]
        self.rep.log(f'Big file: fetching {t.rel} in {len(ranges) + 1} parts at once.')

        def fetch(remote, off, ln):
            with open(tmp, 'r+b') as fh:
                fh.seek(off)

                def write(b):
                    fh.write(b)
                    progress(len(b))
                remote.download_range(t.remote, off, ln, write, self.cancel)

        def extra_worker(c: _Conn):
            try:
                c.ensure()
            except Exception as e:
                self.rep.log(f'Extra connection for {t.rel} not available ({self._fe(e)}); the others carry on.')
                return
            try:
                while True:
                    with lock:
                        if errors or not ranges:
                            return
                        off, ln = ranges.popleft()
                    fetch(c.remote, off, ln)
            except BaseException as e:
                with lock:
                    errors.append(e)
            finally:
                # a clean QUIT when all went well; on errors / cancel just drop the line
                if errors or self.cancel.is_set():
                    c.kill()
                else:
                    try:
                        c.remote.close()
                    except Exception:
                        c.kill()
                with self.lk:
                    if c in self._conns:
                        self._conns.remove(c)
        threads = [threading.Thread(target=extra_worker, args=(c,), daemon=True, name=f'maddrop-seg{c.idx}')
                   for c in extras]
        for th_ in threads:
            th_.start()
        main_dirty = False
        try:
            fetch(conn.remote, *last)
            # ranges no extra connection could take: do them here (this connection is reopened after)
            while True:
                with lock:
                    if errors or not ranges:
                        break
                    off, ln = ranges.popleft()
                main_dirty = True
                fetch(conn.remote, off, ln)
        except BaseException as e:
            with lock:
                errors.append(e)
        for th_ in threads:
            while th_.is_alive():
                th_.join(0.1)
                if self.cancel.is_set():
                    for c in extras:
                        c.kill()
        if main_dirty:
            try:
                conn.remote.close()
            except Exception:
                pass
        if errors or self.cancel.is_set():
            _part_remove(tmp)
            if self.cancel.is_set():
                raise CancelledError()
            raise errors[0]
        if os.path.getsize(tmp) != t.size:
            _part_remove(tmp)
            raise EOFError(f'Download of {t.remote} came back the wrong size')
        os.replace(tmp, t.local)
        return True

    def _is_folder(self, conn: _Conn, path: str) -> bool:
        try:
            return conn.remote.is_dir(path)
        except Exception:
            return False


def download_tree(remote: Remote, rpath: str, local_dir: str, reporter: Reporter,
                  cancel: Optional[threading.Event] = None) -> int:
    """Download one remote file or folder (recursively) over an existing connection.
    Returns the number of files; raises on the first failure (the GUI uses Downloader)."""
    st = remote.stat(norm_remote(rpath))
    if st is None:
        raise FriendlyError(f'{norm_remote(rpath)} does not exist on the server.')
    d = Downloader(lambda: remote, reporter, cancel, retries=0, workers=1, skip_junk=False, keep_open=True)
    res = d.run([(rpath, st.is_dir, st.size)], local_dir)
    if res.failed:
        raise FriendlyError(f'{res.failed[0][0]}: {res.failed[0][1]}')
    return len(res.downloaded)


# -------------------------------------------------------------------------------- profiles
def app_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


PORTABLE_MARKER = 'portable.txt'


def data_dir() -> Path:
    """Where sites, passwords, settings, the transfer queue and trusted servers live: one fixed
    place per Windows user (%APPDATA%\\MadDrop), whichever folder MadDrop runs from - so a new
    version unzipped somewhere else still has everything. An empty portable.txt next to the app
    keeps them next to the app instead (for a USB stick)."""
    if (app_dir() / PORTABLE_MARKER).exists():
        return app_dir()
    if sys.platform == 'win32' and os.environ.get('APPDATA'):
        d = Path(os.environ['APPDATA']) / 'MadDrop'
    else:
        d = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'MadDrop'
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        return app_dir()


PROFILE_FILE_NAME = 'mod_uploader_profiles.json'

PRESETS = {
    'Custom': {'protocol': 'SFTP', 'port': 22, 'check_modinfo': False, 'hint': ''},
    '7 Days to Die (Host Havoc)': {
        'protocol': 'FTP', 'port': 21, 'check_modinfo': True,
        'hint': "Host Havoc: in your Game Control Panel, copy the address from the 'FTP Info' box (looks like "
                '167.114.172.201:8821) and paste it into Host - the port fills in by itself. If the panel says '
                "'SFTP Info' instead, paste it with sftp:// in front. Username/password = your panel login. You "
                "connect to the server's top folder and can browse freely; mods go in the 'Mods' folder there "
                '(double-click to open it).'},
    '7 Days to Die (other host)': {
        'protocol': 'SFTP', 'port': 22, 'check_modinfo': True,
        'hint': "Mods go in the 'Mods' folder in the server's top folder. Copy the address, port, username and "
                "password from your host's panel (paste 'ip:port' into Host)."},
}


class ProfileStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else data_dir() / PROFILE_FILE_NAME
        self.data = {'last_profile': '', 'profiles': {}}
        self.load()

    def load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as fh:
                d = json.load(fh)
            if isinstance(d, dict) and isinstance(d.get('profiles'), dict):
                self.data = d
        except (OSError, ValueError):
            pass

    def save(self):
        # own temp name per process: the window and a scheduled backup may save at the same time
        tmp = f'{self.path}.{os.getpid()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(self.data, fh, indent=2)
        os.replace(tmp, self.path)

    def names(self) -> List[str]:
        return sorted(self.data['profiles'], key=str.lower)

    def get(self, name: str) -> dict:
        return dict(self.data['profiles'].get(name, {}))

    def put(self, name: str, profile: dict):
        self.data['profiles'][name] = profile
        self.data['last_profile'] = name
        self.save()

    def delete(self, name: str):
        self.data['profiles'].pop(name, None)
        if self.data.get('last_profile') == name:
            self.data['last_profile'] = ''
        self.save()

    def set_last_folder(self, name: str, folder: str):
        if name in self.data['profiles']:
            self.data['profiles'][name]['last_remote_path'] = folder
            self.save()


# -------------------------------------------------------------------------------- self-test
def selftest(args: List[str]) -> int:
    import hashlib
    import random
    import tempfile
    proto, host, port, user, pw, report = args[:6]
    lines = []

    def log(m):
        lines.append(m)
    ok = False
    try:
        s = ConnectionSettings(proto.upper(), host, int(port), user, pw, timeout=15)
        rep = Reporter()
        rep.log = log
        tmp = tempfile.mkdtemp(prefix='moddrop_selftest_')
        rnd = random.Random(5)
        src = os.path.join(tmp, 'up')
        want = {}
        for f in range(3):
            for d in ('', 'sub', 'sub/deeper'):
                folder = os.path.join(src, f'Folder{f}', d)
                os.makedirs(folder, exist_ok=True)
                for i in range(10):
                    data = os.urandom(rnd.choice([0, 100, 5000, 70000]))
                    name = os.path.join(folder, f'file{i}.bin')
                    with open(name, 'wb') as fh:
                        fh.write(data)
                    want[os.path.relpath(name, src).replace(os.sep, '/')] = hashlib.md5(data).hexdigest()
        probe = make_remote(s)
        probe.log = log
        try:
            probe.connect()
        except TrustError as te:
            log(f'TRUST: first connection, accepting {te.fingerprint}')
            TRUST.accept(te.kind, te.host, te.port, te.fingerprint, te.key_type)
            probe = make_remote(s)
            probe.log = log
            probe.connect()
        base = rjoin(probe.pwd(), 'MadDropSelfTest')
        probe.close()
        up = Uploader(lambda: make_remote(s), rep, retry_delay=0.2, host_desc=(host, int(port), proto))
        r1 = up.run([os.path.join(src, f'Folder{f}') for f in range(3)], base)
        log(f'UPLOAD: {r1.summary()}  failed={r1.failed[:3]}')
        dst = os.path.join(tmp, 'down')
        os.makedirs(dst)
        dl = Downloader(lambda: make_remote(s), rep, retry_delay=0.2, host_desc=(host, int(port), proto))
        r2 = dl.run([(base, None, 0)], dst)
        log(f'DOWNLOAD: {r2.summary()}  failed={r2.failed[:3]}')
        got = {}
        for cur, _, files in os.walk(os.path.join(dst, 'MadDropSelfTest')):
            for fn in files:
                p = os.path.join(cur, fn)
                with open(p, 'rb') as fh:
                    got[os.path.relpath(p, os.path.join(dst, 'MadDropSelfTest')).replace(os.sep, '/')] = \
                        hashlib.md5(fh.read()).hexdigest()
        ok = not r1.failed and not r2.failed and got == want and len(want) == 90
        log(f'COMPARE: {len(got)} of {len(want)} files identical = {got == want}')
        r3 = make_remote(s)
        r3.log = log
        r3.connect()
        try:
            blob = os.urandom(300000)
            full, half = os.path.join(tmp, 'resume_full.bin'), os.path.join(tmp, 'resume_half.bin')
            with open(full, 'wb') as fh:
                fh.write(blob)
            with open(half, 'wb') as fh:
                fh.write(blob[:123456])
            target = rjoin(base, 'resume_test.bin')
            r3.upload(half, target, lambda n: None)
            r3.upload(full, target, lambda n: None, None, True)
            back = os.path.join(tmp, 'resume_back.bin')
            r3.download(target, back, lambda n: None)
            with open(back, 'rb') as fh:
                resumed = fh.read() == blob
            log(f'RESUME: half-sent upload continued and identical = {resumed}')
        finally:
            r3.close()
        import mod_sites
        try:
            v = mod_sites.Vault({})
            if v.uses_master:
                v.set_master('selftest-master')
            token = v.encrypt('päss wörd 123')
            vault_ok = v.decrypt(token) == 'päss wörd 123' and 'päss' not in token
            log(f'VAULT ({v.backend}): encrypt/decrypt round trip = {vault_ok}')
        except Exception as ve:
            vault_ok = False
            log(f'VAULT: FAILED {type(ve).__name__}: {ve}')
        ok = ok and resumed and vault_ok
        cleanup = make_remote(s)
        cleanup.log = log
        cleanup.connect()
        try:
            delete_tree(cleanup, base)
        finally:
            cleanup.close()
    except Exception as e:
        log(f'EXCEPTION: {type(e).__name__}: {e}')
    lines.append('RESULT: ' + ('PASS' if ok else 'FAIL'))
    with open(report, 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(lines) + '\n')
    return 0 if ok else 1
