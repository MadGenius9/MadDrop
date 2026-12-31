"""MadDrop - helpers that sit next to the transfer engine:

* JobStore    - the transfer queue kept on disk so unfinished transfers resume after a restart
* run_job     - run one stored job again (finished files are skipped, half-done ones continue)
* EditManager - "Edit in place": download to a temp folder, open in the default editor, upload on save
* preview     - what to show for a server file (text / config / log / image), with a size cap, a partial
                fetch for big files, and simple syntax colouring
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import mod_core as core

QUEUE_FILE_NAME = 'moddrop_queue.json'


# ----------------------------------------------------------------------------------- job queue
class JobStore:
    """The unfinished transfers, saved as they start and removed when they end. A job still in the
    file at the next start was interrupted (app closed, PC off, connection never came back)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else core.data_dir() / QUEUE_FILE_NAME
        self.lock = threading.Lock()
        self.jobs = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as fh:
                d = json.load(fh)
            if isinstance(d, dict) and isinstance(d.get('jobs'), dict):
                self.jobs = d['jobs']
        except (OSError, ValueError):
            self.jobs = {}

    def _save(self):
        try:
            if not self.jobs:
                if self.path.exists():
                    self.path.unlink()
                return
            tmp = str(self.path) + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump({'version': 1, 'jobs': self.jobs}, fh, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def add(self, kind: str, site: dict, items: list, dest: str, opts: Optional[dict] = None) -> str:
        """kind 'upload': items = local paths, dest = remote folder.
        kind 'download': items = [remote path, is_dir, size, mtime], dest = local folder.
        `site` = {name, protocol, host, port, username} - never the password."""
        jid = uuid.uuid4().hex[:12]
        with self.lock:
            self.jobs[jid] = {'id': jid, 'kind': kind, 'site': site, 'items': items, 'dest': dest,
                              'opts': opts or {}, 'started': int(time.time()), 'state': 'running'}
            self._save()
        return jid

    def mark(self, jid: str, state: str):
        with self.lock:
            if jid in self.jobs:
                self.jobs[jid]['state'] = state
                self._save()

    def remove(self, jid: str):
        with self.lock:
            if self.jobs.pop(jid, None) is not None:
                self._save()

    def pending(self) -> List[dict]:
        with self.lock:
            return [dict(j) for j in sorted(self.jobs.values(), key=lambda j: j.get('started', 0))]

    def describe(self, job: dict) -> str:
        n = len(job.get('items', []))
        what = 'upload' if job.get('kind') == 'upload' else 'download'
        s = job.get('site', {})
        first = job['items'][0] if job.get('items') else ''
        if isinstance(first, (list, tuple)):
            first = first[0]
        first = os.path.basename(str(first).rstrip('/\\')) or str(first)
        more = f' and {n - 1} more' if n > 1 else ''
        return f"{what} of {first}{more} ({s.get('host', '?')})"


def run_job(job: dict, make_remote: Callable[[], core.Remote], reporter: Optional[core.Reporter] = None,
            cancel: Optional[threading.Event] = None, workers: int = core.DEFAULT_WORKERS,
            skip_junk: bool = True, host_desc=('', 0, ''), retries: int = 6, retry_delay: float = 1.0,
            safe_overwrite: bool = False):
    """Run a stored job again. Files that are already complete are skipped; a half-sent upload or
    half-fetched '.part' is continued where it stopped. Returns the engine's Result / DownResult."""
    if job['kind'] == 'upload':
        eng = core.Uploader(make_remote, reporter, cancel, retries=retries, retry_delay=retry_delay,
                            host_desc=host_desc, workers=workers, skip_junk=skip_junk, safe_overwrite=safe_overwrite)
        eng.resume = True
        return eng.run(list(job['items']), job['dest'])
    eng = core.Downloader(make_remote, reporter, cancel, retries=retries, retry_delay=retry_delay,
                          host_desc=host_desc, workers=workers, skip_junk=skip_junk)
    eng.resume = True
    return eng.run([tuple(i) for i in job['items']], job['dest'])


# ------------------------------------------------------------------------------ edit in place
TEXT_EXTS = {'.xml', '.txt', '.cfg', '.conf', '.config', '.json', '.ini', '.log', '.lua', '.cs', '.js', '.ts',
             '.py', '.yml', '.yaml', '.toml', '.properties', '.sh', '.bat', '.cmd', '.ps1', '.md', '.csv',
             '.html', '.htm', '.css', '.php', '.sql', '.env', '.nfo', '.sii', '.cfg.bak', '.xsd', '.xsl'}


def looks_like_text(path: str) -> bool:
    """Known text extension, or the first 8 KB has no NUL bytes and decodes as UTF-8/Latin-1."""
    if os.path.splitext(path)[1].lower() in TEXT_EXTS:
        return True
    try:
        with open(path, 'rb') as fh:
            head = fh.read(8192)
    except OSError:
        return False
    if b'\x00' in head:
        return False
    try:
        head.decode('utf-8')
        return True
    except UnicodeDecodeError:
        return False


def find_editor() -> Optional[str]:
    """Best installed text editor on Windows: Notepad++, then VS Code, then Notepad."""
    if sys.platform != 'win32':
        return None
    pf = [os.environ.get(k, '') for k in ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432')]
    local = os.environ.get('LOCALAPPDATA', '')
    cands = [os.path.join(p, 'Notepad++', 'notepad++.exe') for p in pf if p]
    cands += [os.path.join(local, 'Programs', 'Microsoft VS Code', 'Code.exe')] if local else []
    cands += [os.path.join(p, 'Microsoft VS Code', 'Code.exe') for p in pf if p]
    for c in cands:
        if os.path.isfile(c):
            return c
    return 'notepad.exe'


def installed_programs() -> List[Tuple[str, str]]:
    """Programs to offer in MadDrop's "Open with" pop-up: (label, command). Text editors found on
    this PC first, then Notepad (always there on Windows), then the Windows default program.
    The command 'windows' means "whatever Windows uses for this file type"."""
    out = []
    if sys.platform == 'win32':
        pf = [os.environ.get(k, '') for k in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)')]
        pf = [p for i, p in enumerate(pf) if p and p not in pf[:i]]
        local = os.environ.get('LOCALAPPDATA', '')
        cands = [
            ('Notepad++', [os.path.join(p, 'Notepad++', 'notepad++.exe') for p in pf]),
            ('Visual Studio Code', ([os.path.join(local, 'Programs', 'Microsoft VS Code', 'Code.exe')] if local else [])
             + [os.path.join(p, 'Microsoft VS Code', 'Code.exe') for p in pf]),
            ('Sublime Text', [os.path.join(p, d, 'sublime_text.exe') for p in pf
                              for d in ('Sublime Text', 'Sublime Text 3', 'Sublime Text 4')]),
            ('Notepad3', [os.path.join(p, 'Notepad3', 'Notepad3.exe') for p in pf]),
        ]
        for label, paths in cands:
            hit = next((x for x in paths if os.path.isfile(x)), None)
            if hit:
                out.append((label, hit))
        out.append(('Notepad', 'notepad.exe'))
        out.append(('Windows default program', 'windows'))
    else:
        for label, exe in (('gedit', 'gedit'), ('Kate', 'kate'), ('Visual Studio Code', 'code'),
                           ('Mousepad', 'mousepad'), ('nano (terminal)', 'nano')):
            hit = shutil.which(exe)
            if hit:
                out.append((label, hit))
        out.append(('Default program', 'windows'))
    return out


def program_label(cmd: str) -> str:
    for label, c in installed_programs():
        if c == cmd:
            return label
    return os.path.splitext(os.path.basename(cmd))[0] or cmd


def program_ok(cmd: str) -> bool:
    """Can this remembered program still be started?"""
    if cmd in ('windows', 'notepad.exe'):
        return True
    return bool(cmd) and (os.path.isfile(cmd) or shutil.which(cmd) is not None)


def launch(cmd: str, path: str):
    """Open `path` with `cmd` (a program path, 'notepad.exe', or 'windows' for the file type's own
    program). Raises OSError with a plain message if it cannot be started."""
    if cmd == 'windows':
        if sys.platform == 'win32':
            try:
                os.startfile(path)
            except OSError as e:
                raise OSError('Windows has no program set for this kind of file. Pick a program instead '
                              '(Notepad works for any text file).') from e
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    try:
        subprocess.Popen([cmd, path])
    except OSError as e:
        raise OSError(f'Could not start {program_label(cmd)} ({e.strerror or e}). '
                      f'Is it still installed? Pick another program.') from e


def open_with_dialog(path: str):
    """Windows' own 'How do you want to open this file?' picker."""
    if sys.platform == 'win32':
        subprocess.Popen(['rundll32.exe', 'shell32.dll,OpenAs_RunDLL', path])
    else:
        default_opener(path)


def show_in_folder(path: str):
    if sys.platform == 'win32':
        subprocess.Popen(['explorer.exe', '/select,', os.path.normpath(path)])
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', path])
    else:
        subprocess.Popen(['xdg-open', os.path.dirname(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def default_opener(path: str, editor: str = ''):
    """Open a file for editing.
    editor = ''        -> text files go to the best editor (Notepad++ / VS Code / Notepad), everything
                          else to the program Windows uses for it
    editor = 'windows' -> always the Windows default program
    editor = <exe>     -> always that program
    If Windows has no program for the file type ('The system cannot find the file specified'),
    text files fall back to Notepad and other files get the 'Open with' picker."""
    if sys.platform != 'win32':
        if editor and editor not in ('windows',) and os.path.exists(editor):
            subprocess.Popen([editor, path])
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', path])
        else:
            subprocess.Popen(['xdg-open', path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    if editor and editor != 'windows':
        if os.path.isfile(editor) or os.path.basename(editor).lower() == 'notepad.exe':
            subprocess.Popen([editor, path])
            return
    text = looks_like_text(path)
    if text and editor != 'windows':
        subprocess.Popen([find_editor(), path])
        return
    try:
        os.startfile(path)
    except OSError:
        # no program is associated with this file type
        if text:
            subprocess.Popen(['notepad.exe', path])
        else:
            open_with_dialog(path)


@dataclass
class EditSession:
    key: str
    remote: str
    local: str
    site: str
    sig: Tuple[int, int] = (0, 0)
    remote_sig: Tuple[Optional[int], int] = (None, 0)
    uploads: int = 0
    state: str = 'editing'
    error: str = ''
    last_upload: float = 0.0
    pending_since: float = 0.0


class EditManager:
    """Downloads a server file to a temp folder, opens it in the default editor and watches it.
    Every save is uploaded straight back. `notify(event, session, text)` is called from the watcher
    thread: events 'opened', 'uploading', 'uploaded', 'error', 'closed'."""

    def __init__(self, make_remote: Callable[[], core.Remote], opener: Callable[[str], None] = default_opener,
                 notify: Optional[Callable[[str, EditSession, str], None]] = None, interval: float = 0.4,
                 settle: float = 0.6, temp_root: Optional[str] = None, site: str = ''):
        self.make_remote = make_remote
        self.opener = opener
        self.notify = notify or (lambda *a: None)
        self.interval = interval
        self.settle = settle
        self.site = site
        self.temp_root = temp_root or os.path.join(tempfile.gettempdir(), 'MadDrop_edit')
        self.sessions = {}
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None

    @property
    def count(self) -> int:
        with self.lock:
            return len(self.sessions)

    def start(self, remote_path: str, open_now: bool = True,
              opener: Optional[Callable[[str], None]] = None) -> EditSession:
        """Download (synchronously) and open. Raises on download errors. `opener` overrides the
        manager's one for this open (used by 'Open with...')."""
        remote_path = core.norm_remote(remote_path)
        key = hashlib.sha1((self.site + '|' + remote_path).encode('utf-8')).hexdigest()[:10]
        with self.lock:
            existing = self.sessions.get(key)
        if existing:
            if open_now:
                self._open(existing, opener)
            return existing
        folder = os.path.join(self.temp_root, key)
        os.makedirs(folder, exist_ok=True)
        local = os.path.join(folder, posixpath.basename(remote_path) or 'file')
        r = self.make_remote()
        try:
            r.connect()
            st = r.stat_file(remote_path)
            if st is None or st.is_dir:
                raise core.FriendlyError(f'{remote_path} is not a file on the server.')
            r.download(remote_path, local, lambda n: None, None)
            rsig = (st.mtime, st.size)
        finally:
            try:
                r.close()
            except Exception:
                pass
        s = EditSession(key, remote_path, local, self.site, self._sig(local), rsig)
        with self.lock:
            self.sessions[key] = s
        self._ensure_thread()
        # "opened" only once the program really started (else the error says why it did not)
        if not open_now or self._open(s, opener):
            self.notify('opened', s, f'Editing {posixpath.basename(remote_path)} - saves go back to the server '
                                     f'automatically.')
        return s

    def stop(self, key: str, delete_local: bool = True):
        with self.lock:
            s = self.sessions.pop(key, None)
        if s:
            if delete_local:
                shutil.rmtree(os.path.dirname(s.local), ignore_errors=True)
            self.notify('closed', s, f'Stopped editing {posixpath.basename(s.remote)}')

    def stop_all(self, delete_local: bool = True):
        with self.lock:
            keys = list(self.sessions)
        for k in keys:
            self.stop(k, delete_local)
        self._stop.set()

    def sync_now(self, key: str):
        """Upload the local copy right now (used by tests and a 'save now' button)."""
        with self.lock:
            s = self.sessions.get(key)
        if s:
            self._upload(s)

    @staticmethod
    def _sig(path: str) -> Tuple[int, int]:
        try:
            st = os.stat(path)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return 0, -1

    def _open(self, s: EditSession, opener: Optional[Callable[[str], None]] = None) -> bool:
        try:
            (opener or self.opener)(s.local)
            return True
        except Exception as e:
            self.notify('error', s, f'Could not open the editor: {e}')
            return False

    def _ensure_thread(self):
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._watch, daemon=True, name='moddrop-edit-watch')
            self._thread.start()

    def _watch(self):
        while not self._stop.is_set():
            with self.lock:
                sessions = list(self.sessions.values())
            now = time.time()
            for s in sessions:
                if s.state == 'uploading':
                    continue
                sig = self._sig(s.local)
                if sig[1] < 0:
                    continue
                if sig != s.sig:
                    if s.pending_since == 0.0:
                        s.pending_since = now
                        s.pending_sig = sig
                    elif getattr(s, 'pending_sig', None) != sig:
                        s.pending_sig = sig
                        s.pending_since = now
                    elif now - s.pending_since >= self.settle:
                        s.pending_since = 0.0
                        self._upload(s)
                else:
                    s.pending_since = 0.0
            self._stop.wait(self.interval)

    def _upload(self, s: EditSession):
        s.state = 'uploading'
        sig = self._sig(s.local)
        name = posixpath.basename(s.remote)
        self.notify('uploading', s, f'Saving {name} to the server...')
        try:
            r = self.make_remote()
            attempt = 0
            while True:
                try:
                    r.connect()
                    changed = ''
                    st = r.stat_file(s.remote)
                    if st is not None and (st.mtime, st.size) != s.remote_sig and st.size != s.remote_sig[1]:
                        changed = ' (the server copy had changed since you opened it - it was replaced)'
                    r.upload(s.local, s.remote, lambda n: None, None)
                    try:
                        st2 = r.stat_file(s.remote)
                        s.remote_sig = (st2.mtime, st2.size) if st2 else s.remote_sig
                    except Exception:
                        pass
                    break
                except Exception as e:
                    attempt += 1
                    if attempt > 3 or not core.is_retryable(e, True):
                        raise
                    try:
                        r.close()
                    except Exception:
                        pass
                    time.sleep(min(8.0, 0.5 * 2 ** attempt))
            try:
                r.close()
            except Exception:
                pass
            s.sig = sig
            s.uploads += 1
            s.last_upload = time.time()
            s.state = 'editing'
            s.error = ''
            self.notify('uploaded', s, f'Saved {name} to the server{changed}')
        except Exception as e:
            s.state = 'editing'
            s.error = core.friendly_error(e, self.site, 0, '')
            s.sig = s.sig
            self.notify('error', s, f'Could not save {name}: {s.error}')


# ------------------------------------------------------------------------------------ preview
TEXT_EXT = {'txt', 'xml', 'json', 'cfg', 'cfgx', 'ini', 'log', 'yml', 'yaml', 'toml', 'conf', 'config',
            'properties', 'csv', 'md', 'lua', 'js', 'py', 'cs', 'sh', 'bat', 'cmd', 'html', 'htm', 'css', 'sql',
            'xsd', 'xaml', 'lst', 'list', 'env', 'rules', 'motd', 'gitignore', 'dll.config', 'java', 'c', 'h', 'cpp'}
IMAGE_EXT = {'png', 'jpg', 'jpeg', 'gif', 'bmp', 'ico', 'webp', 'tif', 'tiff'}
TEXT_CAP = 262144
IMAGE_CAP = 8388608
LOG_EXT = {'log', 'out', 'err'}


def _ext(name: str) -> str:
    base = name.lower()
    if base.endswith('.log') or re.search(r'\.log\.\d+$', base):
        return 'log'
    return base.rpartition('.')[2] if '.' in base else ''


def classify(name: str) -> str:
    """'text' | 'image' | 'binary' from the file name."""
    e = _ext(name)
    if e in IMAGE_EXT:
        return 'image'
    if e in TEXT_EXT or e in LOG_EXT:
        return 'text'
    if name.lower() in ('readme', 'license', 'makefile', 'dockerfile', 'motd'):
        return 'text'
    return 'binary'


@dataclass
class Preview:
    kind: str
    name: str
    size: int
    data: bytes = b''
    text: str = ''
    syntax: str = ''
    note: str = ''
    truncated: bool = False


def decode_text(data: bytes) -> str:
    if data.startswith(b'\xef\xbb\xbf'):
        data = data[3:]
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        try:
            return data.decode('utf-16')
        except UnicodeDecodeError:
            pass
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        try:
            return data.decode('cp1252')
        except UnicodeDecodeError:
            return data.decode('latin-1')


def looks_binary(data: bytes) -> bool:
    return b'\x00' in data[:4096] and data[:2] not in (b'\xff\xfe', b'\xfe\xff')


def syntax_for(name: str) -> str:
    e = _ext(name)
    if e in ('xml', 'xsd', 'xaml', 'html', 'htm', 'config', 'csproj'):
        return 'xml'
    if e == 'json':
        return 'json'
    if e in ('ini', 'cfg', 'conf', 'properties', 'toml', 'env'):
        return 'ini'
    if e in LOG_EXT:
        return 'log'
    if e in ('txt', 'out', '') and 'log' in name.lower().split('.')[0].replace('_', ' ').replace('-', ' ').split():
        return 'log'
    return 'plain'


def fetch_preview(remote: core.Remote, path: str, size: Optional[int] = None, text_cap: int = TEXT_CAP,
                  image_cap: int = IMAGE_CAP) -> Preview:
    """Read what the preview needs from an ALREADY CONNECTED remote (use a spare connection: cutting a
    transfer short leaves the control connection in an odd state)."""
    name = posixpath.basename(path)
    kind = classify(name)
    if size is None:
        st = remote.stat_file(path)
        size = st.size if st else 0
    if kind == 'binary':
        head = remote.read_range(path, 0, 2048) if size else b''
        if head and not looks_binary(head):
            kind = 'text'
        else:
            return Preview('binary', name, size, note='No preview for this kind of file.')
    if kind == 'image':
        if size > image_cap:
            return Preview('toolarge', name, size,
                           note=f'Image is {core.human_size(size)} - previews stop at {core.human_size(image_cap)}.')
        return Preview('image', name, size, data=remote.read_range(path, 0, size))
    syn = syntax_for(name)
    tail = syn == 'log' and size > text_cap
    if size > text_cap:
        offset = size - text_cap if tail else 0
        data = remote.read_range(path, offset, text_cap)
        txt = decode_text(data)
        if tail and '\n' in txt:
            txt = txt.split('\n', 1)[1]
        elif not tail and '\n' in txt:
            txt = txt.rsplit('\n', 1)[0]
        note = (f'Showing the last {core.human_size(text_cap)} of {core.human_size(size)}' if tail
                else f'Showing the first {core.human_size(text_cap)} of {core.human_size(size)}')
        return Preview('text', name, size, data=data, text=txt, syntax=syn, note=note, truncated=True)
    data = remote.read_range(path, 0, size) if size else b''
    if looks_binary(data):
        return Preview('binary', name, size, note='No preview for this kind of file.')
    return Preview('text', name, size, data=data, text=decode_text(data), syntax=syn)


def fetch_preview_standalone(make_remote: Callable[[], core.Remote], path: str, size: Optional[int] = None,
                             **kw) -> Preview:
    r = make_remote()
    try:
        r.connect()
        return fetch_preview(r, path, size, **kw)
    finally:
        try:
            r.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------- syntax colouring
_XML = [('comment', re.compile(r'<!--.*?-->', re.S)),
        ('tag', re.compile(r'</?[A-Za-z_][\w:.-]*|/?>|<\?[\w-]+|\?>')),
        ('attr', re.compile(r'\b[A-Za-z_][\w:.-]*(?==)')),
        ('string', re.compile(r'"[^"\n]*"|\'[^\'\n]*\''))]
_JSON = [('key', re.compile(r'"(?:[^"\\\n]|\\.)*"(?=\s*:)')),
         ('string', re.compile(r'"(?:[^"\\\n]|\\.)*"')),
         ('number', re.compile(r'-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b')),
         ('keyword', re.compile(r'\b(?:true|false|null)\b'))]
_INI = [('comment', re.compile(r'^[ \t]*[;#].*$', re.M)),
        ('section', re.compile(r'^[ \t]*\[[^\]\n]*\]', re.M)),
        ('key', re.compile(r'^[ \t]*[\w.\- ]+?(?=[ \t]*[=:])', re.M)),
        ('number', re.compile(r'(?<==)[ \t]*-?\d+(?:\.\d+)?[ \t]*$', re.M))]
_LOG = [('time', re.compile(r'\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?Z?|\b\d\d:\d\d:\d\d(?:[.,]\d+)?\b')),
        ('error', re.compile(r'^.*\b(?:ERR(?:OR)?|EXC(?:EPTION)?|FATAL|SEVERE|CRIT(?:ICAL)?)\b.*$', re.M)),
        ('warn', re.compile(r'^.*\b(?:WRN|WARN(?:ING)?)\b.*$', re.M)),
        ('info', re.compile(r'\b(?:INF|INFO)\b'))]
_RULES = {'xml': _XML, 'json': _JSON, 'ini': _INI, 'log': _LOG}
_OVERLAY = {'log'}


def highlight(text: str, syntax: str, limit: int = 200000) -> List[Tuple[str, int, int]]:
    rules = _RULES.get(syntax)
    if not rules:
        return []
    text = text[:limit]
    taken = []
    out = []

    def free(s: int, e: int) -> bool:
        return not any(s < te and e > ts for ts, te in taken)
    for tag, rx in rules:
        for m in rx.finditer(text):
            s, e = m.span()
            if s == e:
                continue
            if syntax in _OVERLAY and tag in ('error', 'warn'):
                out.append((tag, s, e))
                continue
            if free(s, e):
                taken.append((s, e))
                out.append((tag, s, e))
    return out


def recycle(paths: List[str]):
    """Send files/folders to the Windows Recycle Bin (restorable). Elsewhere: delete them."""
    paths = [os.path.abspath(p) for p in paths if os.path.exists(p)]
    if not paths:
        return
    if sys.platform != 'win32':
        for p in paths:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
        return
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [('hwnd', wintypes.HWND), ('wFunc', wintypes.UINT), ('pFrom', wintypes.LPCWSTR),
                    ('pTo', wintypes.LPCWSTR), ('fFlags', ctypes.c_uint16), ('fAnyOperationsAborted', wintypes.BOOL),
                    ('hNameMappings', ctypes.c_void_p), ('lpszProgressTitle', wintypes.LPCWSTR)]
    fo_delete, fof_allowundo, fof_noconfirmation, fof_noerrorui = 3, 0x40, 0x10, 0x400
    # no FOF_SILENT: for a big folder Windows shows its own progress window (with Cancel)
    op = SHFILEOPSTRUCTW(None, fo_delete, '\0'.join(paths) + '\0', None,
                         fof_allowundo | fof_noconfirmation | fof_noerrorui, False, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc or op.fAnyOperationsAborted:
        raise OSError(f'Windows could not move it to the Recycle Bin (code {rc}). Is a file still open somewhere?')
