"""MadDrop - folder sync with a preview.

1. `scan_local` / `scan_remote` list both folders (files and empty folders).
2. `compare` turns the two listings into a list of SyncItem (new / changed / delete / conflict),
   by size and modified time, for one direction: "up", "down" or "mirror" (two-way).
3. The user ticks what to do; `apply` runs exactly the ticked items through the normal transfer
   engine (parallel connections, overwrite-safe, resumable) and does the deletions.

Nothing is changed on either side until `apply` is called.
"""
from __future__ import annotations

import os
import posixpath
import shutil
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import mod_core as core

DIRECTIONS = ('up', 'down', 'mirror')
MAX_MDTM_CHECKS = 400


@dataclass
class Entry:
    is_dir: bool
    size: int
    mtime: Optional[int]


@dataclass
class SyncItem:
    rel: str
    kind: str
    action: str
    is_dir: bool = False
    size: int = 0
    target_size: Optional[int] = None
    mtime: Optional[int] = None
    target_mtime: Optional[int] = None
    checked: bool = True
    note: str = ''

    @property
    def label(self) -> str:
        return {'new': 'New', 'changed': 'Changed', 'delete': 'Deleted on target', 'conflict': 'Conflict'}[self.kind]


@dataclass
class SyncSummary:
    uploaded: int = 0
    downloaded: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False

    def text(self) -> str:
        bits = []
        if self.uploaded:
            bits.append(f'{self.uploaded} uploaded')
        if self.downloaded:
            bits.append(f'{self.downloaded} downloaded')
        if self.deleted:
            bits.append(f'{self.deleted} deleted')
        if self.skipped:
            bits.append(f'{self.skipped} skipped')
        if self.failed:
            bits.append(f'{len(self.failed)} FAILED')
        if self.cancelled:
            bits.append('CANCELLED')
        return ', '.join(bits) or 'nothing to do'


def scan_local(root: str, skip_junk: bool = True, cancel: Optional[threading.Event] = None,
               progress: Optional[Callable[[int, int, str], None]] = None) -> Dict[str, Entry]:
    out = {}
    folders = files = 0
    stack = [('', root)]
    while stack:
        rel, path = stack.pop()
        if cancel is not None and cancel.is_set():
            raise core.CancelledError()
        try:
            it = list(os.scandir(path))
        except OSError:
            continue
        for e in it:
            if core._is_junk(e.name, skip_junk):
                continue
            r = f'{rel}/{e.name}' if rel else e.name
            try:
                if e.is_dir(follow_symlinks=True):
                    out[r] = Entry(True, 0, None)
                    folders += 1
                    stack.append((r, e.path))
                else:
                    st = e.stat()
                    out[r] = Entry(False, st.st_size, int(st.st_mtime))
                    files += 1
            except OSError:
                continue
        if progress:
            progress(folders, files, rel or '/')
    return out


def scan_remote(remote: core.Remote, root: str, skip_junk: bool = True,
                cancel: Optional[threading.Event] = None,
                progress: Optional[Callable[[int, int, str], None]] = None,
                make_remote: Optional[Callable[[], core.Remote]] = None, workers: int = 1) -> Dict[str, Entry]:
    """Everything under `root` on the server. With make_remote and workers > 1, up to workers - 1
    extra connections help once a few folders are waiting (each folder costs about three round
    trips). An extra connection that is refused or drops hands its folder back to the others."""
    out = {}
    count = [0, 0]                                  # folders, files
    stack = [('', core.norm_remote(root))]
    cv = threading.Condition()
    busy = [0]
    stop = [False]
    helpers = []

    def add(rel, path, entries):
        for e in entries:
            if core._is_junk(e.name, skip_junk):
                continue
            r = f'{rel}/{e.name}' if rel else e.name
            if e.is_dir:
                out[r] = Entry(True, 0, None)
                count[0] += 1
                stack.append((r, core.rjoin(path, e.name)))
            else:
                out[r] = Entry(False, e.size or 0, e.mtime)
                count[1] += 1
        if progress:
            progress(count[0], count[1], rel or '/')

    def walk(r):
        while True:
            with cv:
                while not stack and busy[0] and not stop[0]:
                    if cancel is not None and cancel.is_set():
                        break
                    cv.wait(0.1)
                if cancel is not None and cancel.is_set():
                    raise core.CancelledError()
                if stop[0] or not stack:
                    return
                rel, path = stack.pop()
                busy[0] += 1
            entries = None
            try:
                entries = r.listdir(path)
            finally:
                with cv:
                    busy[0] -= 1
                    if entries is None:
                        stack.append((rel, path))
                    else:
                        add(rel, path, entries)
                    cv.notify_all()
            if r is remote and make_remote is not None and not helpers and len(stack) >= 4:
                for _ in range(min(workers - 1, len(stack) - 1)):
                    th = threading.Thread(target=helper, daemon=True, name='maddrop-list')
                    helpers.append(th)
                    th.start()

    def helper():
        r = None
        try:
            r = make_remote()
            r.connect()
            walk(r)
        except Exception:
            pass                                    # the other connections carry on
        finally:
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
    try:
        walk(remote)
    finally:
        with cv:
            stop[0] = True
            cv.notify_all()
    return out


def _try_mtime(pm, path) -> Optional[int]:
    try:
        return pm(path)
    except core.CancelledError:
        raise
    except Exception:
        return None


def _same(lo: Entry, ro: Entry, remote: Optional[core.Remote], remote_path: str, budget: List[int],
          remote_preserves: bool, want_time: bool = False) -> Tuple[Optional[bool], Optional[int]]:
    """Is the server's file the same as the PC's? Returns (same, remote mtime used). `same` is
    None when it cannot be told: same size, but no trustworthy server date for the file.

    SFTP and MLSD listings carry exact dates. A LIST-only FTP server's dates are useless, so a
    same-size file costs one MDTM, out of `budget` (budget[0]: calls left, budget[1]: MDTM
    failures in a row - a server that never answers MDTM stops being asked)."""
    exact = remote is None or getattr(remote, 'listing_mtime_exact', True)
    pm = None if exact else getattr(remote, 'precise_mtime', None)

    def ask():
        if pm is None or budget[0] <= 0:
            return None
        budget[0] -= 1
        m = _try_mtime(pm, remote_path)
        budget[1] = 0 if m is not None else budget[1] + 1
        if budget[1] >= 5:
            budget[0] = 0
        return m
    if lo.size != ro.size:
        # different either way; the date only helps pick a side in mirror mode
        rm = ro.mtime if exact else None
        if want_time and not exact:
            rm = ask()
        return False, rm
    rm = ro.mtime if exact else ask()
    if rm is None or lo.mtime is None:
        return None, rm
    if abs(rm - lo.mtime) <= core.MTIME_TOLERANCE:
        return True, rm
    if not remote_preserves and rm >= lo.mtime - core.MTIME_TOLERANCE:
        # the server cannot keep our dates: a copy at least as new as ours is the one we sent
        return True, rm
    return False, rm


def compare(local: Dict[str, Entry], remote_map: Dict[str, Entry], direction: str,
            remote: Optional[core.Remote] = None, remote_root: str = '/', delete_extras: bool = False,
            cancel: Optional[threading.Event] = None) -> List[SyncItem]:
    """The diff, sorted by path. one-way: the source wins and extras on the target are listed as
    'Deleted on target' (ticked only when delete_extras). mirror: new files go both ways, the newer
    copy of a changed file wins; an undecidable difference is a conflict (unticked)."""
    if direction not in DIRECTIONS:
        raise ValueError(direction)
    preserves = bool(getattr(remote, 'preserves_mtime', True)) and not getattr(remote, 'mtime_unsupported', False)
    budget = [MAX_MDTM_CHECKS, 0]
    items = []
    keys = sorted(set(local) | set(remote_map), key=lambda k: (k.count('/'), k.lower()))
    local_has_children = {k.rpartition('/')[0] for k in local if '/' in k}
    remote_has_children = {k.rpartition('/')[0] for k in remote_map if '/' in k}
    only_remote_dirs = {k for k, v in remote_map.items() if v.is_dir and k not in local}
    only_local_dirs = {k for k, v in local.items() if v.is_dir and k not in remote_map}

    def inside(rel: str, dirs: set) -> bool:
        parts = rel.split('/')
        return any('/'.join(parts[:n]) in dirs for n in range(1, len(parts)))
    for rel in keys:
        if cancel is not None and cancel.is_set():
            raise core.CancelledError()
        lo, ro = local.get(rel), remote_map.get(rel)
        if direction == 'up' and ro is not None and lo is None:
            if inside(rel, only_remote_dirs):
                continue
            if ro.is_dir:
                items.append(SyncItem(rel, 'delete', 'delete_remote', True, 0, None, None, None,
                                      checked=delete_extras, note='folder only on the server'))
                continue
        if direction == 'down' and lo is not None and ro is None:
            if inside(rel, only_local_dirs):
                continue
            if lo.is_dir:
                items.append(SyncItem(rel, 'delete', 'delete_local', True, 0, None, None, None,
                                      checked=delete_extras, note='folder only on this PC'))
                continue
        if lo is not None and ro is None:
            if lo.is_dir:
                if rel in local_has_children:
                    continue
                if direction in ('up', 'mirror'):
                    items.append(SyncItem(rel, 'new', 'upload', True, 0, note='empty folder'))
            elif direction in ('up', 'mirror'):
                items.append(SyncItem(rel, 'new', 'upload', False, lo.size, None, lo.mtime, None))
            elif direction == 'down':
                items.append(SyncItem(rel, 'delete', 'delete_local', lo.is_dir, lo.size, None, lo.mtime, None,
                                      checked=delete_extras, note='only on this PC'))
        elif ro is not None and lo is None:
            if ro.is_dir:
                if rel in remote_has_children:
                    continue
                if direction in ('down', 'mirror'):
                    items.append(SyncItem(rel, 'new', 'download', True, 0, note='empty folder'))
            elif direction in ('down', 'mirror'):
                items.append(SyncItem(rel, 'new', 'download', False, ro.size, None, ro.mtime, None))
            elif direction == 'up':
                items.append(SyncItem(rel, 'delete', 'delete_remote', ro.is_dir, ro.size, None, ro.mtime, None,
                                      checked=delete_extras, note='only on the server'))
        elif lo is not None and ro is not None:
            if lo.is_dir and ro.is_dir:
                continue
            if lo.is_dir != ro.is_dir:
                items.append(SyncItem(rel, 'conflict', 'upload' if direction != 'down' else 'download', False,
                                      lo.size, ro.size, lo.mtime, ro.mtime, checked=False,
                                      note='a file on one side, a folder on the other'))
                continue
            same, rm = _same(lo, ro, remote, core.rjoin(remote_root, rel), budget, preserves,
                             want_time=direction == 'mirror')
            if same:
                continue
            if same is None:
                # same size, unknown server date: don't guess - show it, unticked
                if direction == 'down':
                    items.append(SyncItem(rel, 'conflict', 'download', False, ro.size, lo.size, rm, lo.mtime,
                                          checked=False, note='same size; the server gave no date to compare'))
                else:
                    items.append(SyncItem(rel, 'conflict', 'upload', False, lo.size, ro.size, lo.mtime, rm,
                                          checked=False, note='same size; the server gave no date to compare'))
                continue
            lm, rmt = lo.mtime or 0, rm or 0
            if direction == 'up':
                newer_target = rmt > lm + core.MTIME_TOLERANCE and preserves
                items.append(SyncItem(rel, 'conflict' if newer_target else 'changed', 'upload', False, lo.size,
                                      ro.size, lo.mtime, rm, checked=not newer_target,
                                      note='the server copy is newer' if newer_target else ''))
            elif direction == 'down':
                newer_target = lm > rmt + core.MTIME_TOLERANCE and preserves
                items.append(SyncItem(rel, 'conflict' if newer_target else 'changed', 'download', False, ro.size,
                                      lo.size, rm, lo.mtime, checked=not newer_target,
                                      note='the PC copy is newer' if newer_target else ''))
            elif abs(lm - rmt) <= core.MTIME_TOLERANCE or not preserves:
                items.append(SyncItem(rel, 'conflict', 'upload', False, lo.size, ro.size, lo.mtime, rm,
                                      checked=False, note='same date but different size - pick a side'))
            elif lm > rmt:
                items.append(SyncItem(rel, 'changed', 'upload', False, lo.size, ro.size, lo.mtime, rm,
                                      note='PC copy is newer'))
            else:
                items.append(SyncItem(rel, 'changed', 'download', False, ro.size, lo.size, rm, lo.mtime,
                                      note='server copy is newer'))
    return items


def preview(local_root: str, remote: core.Remote, remote_root: str, direction: str, skip_junk: bool = True,
            delete_extras: bool = False, cancel: Optional[threading.Event] = None,
            progress: Optional[Callable[[str, int, int, str], None]] = None,
            make_remote: Optional[Callable[[], core.Remote]] = None, workers: int = 1) -> List[SyncItem]:
    """List both sides and compare. `progress(side, folders, files, current)`."""
    lp = (lambda f, n, c: progress('PC', f, n, c)) if progress else None
    rp = (lambda f, n, c: progress('Server', f, n, c)) if progress else None
    lm = scan_local(local_root, skip_junk, cancel, lp)
    rm = scan_remote(remote, remote_root, skip_junk, cancel, rp, make_remote, workers)
    return compare(lm, rm, direction, remote, remote_root, delete_extras, cancel)


def _stamp_downloads(tasks: List['core.DownTask'], make_remote: Callable[[], core.Remote],
                     cancel: threading.Event):
    """Give each downloaded file the server's modified time, so the next preview sees it as unchanged.
    LIST-only FTP servers list local-time, minute-precise dates: those get the exact MDTM time instead."""
    exact = {}
    r = None
    try:
        r = make_remote()
        r.connect()
        pm = getattr(r, 'precise_mtime', None)
        if pm is not None:
            for t in tasks[:MAX_MDTM_CHECKS]:
                if cancel.is_set():
                    break
                try:
                    m = pm(t.remote)
                except Exception:
                    m = None
                if m is None:
                    break
                exact[t.remote] = m
    except Exception:
        pass
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass
    for t in tasks:
        m = exact.get(t.remote) or t.mtime
        if m and os.path.exists(t.local):
            try:
                os.utime(t.local, (m, m))
            except OSError:
                pass


def apply(items: List[SyncItem], local_root: str, remote_root: str, make_remote: Callable[[], core.Remote],
          reporter: Optional[core.Reporter] = None, cancel: Optional[threading.Event] = None,
          workers: int = core.DEFAULT_WORKERS, host_desc=('', 0, ''), retries: int = 3,
          retry_delay: float = 1.0, safe_overwrite: bool = False) -> SyncSummary:
    """Do the ticked items. Order: deletions, then downloads, then uploads."""
    rep = reporter or core.Reporter()
    cancel = cancel or threading.Event()
    todo = [i for i in items if i.checked]
    out = SyncSummary()
    remote_root = core.norm_remote(remote_root)

    dels = [i for i in todo if i.action == 'delete_local']
    for i in sorted(dels, key=lambda x: -x.rel.count('/')):
        if cancel.is_set():
            out.cancelled = True
            return out
        try:
            p = os.path.join(local_root, *i.rel.split('/'))
            if os.path.isdir(p):
                shutil.rmtree(p)
            elif os.path.exists(p):
                os.remove(p)
            out.deleted += 1
            rep.log(f'DELETED {i.rel}')
        except Exception as e:
            out.failed.append((i.rel, core.friendly_error(e, *host_desc)))
    dels = {core.rjoin(remote_root, i.rel): i for i in todo if i.action == 'delete_remote'}
    if dels:
        try:
            r = core.delete_many(make_remote, [(p, i.is_dir) for p, i in dels.items()], rep, cancel, workers,
                                 retries, host_desc)
        except Exception as e:
            msg = core.friendly_error(e, *host_desc)
            out.failed += [(i.rel, msg) for i in dels.values()]
        else:
            if r.cancelled:
                out.cancelled = True
                return out
            bad = {}
            for path, msg in r.failed:               # may be a file deep inside a deleted folder
                p = path.rstrip('/')
                while p not in dels and p != '/':
                    p = posixpath.dirname(p)
                if p in dels:
                    bad.setdefault(dels[p].rel, msg)
            out.failed += list(bad.items())
            out.deleted += len(dels) - len(bad)

    downs = [i for i in todo if i.action == 'download']
    for d in (i for i in downs if i.is_dir):
        os.makedirs(os.path.join(local_root, *d.rel.split('/')), exist_ok=True)
    dfiles = [core.DownTask(core.rjoin(remote_root, i.rel), os.path.join(local_root, *i.rel.split('/')),
                            i.size, i.rel, i.mtime)
              for i in downs if not i.is_dir]
    if dfiles and not cancel.is_set():
        eng = core.Downloader(make_remote, rep, cancel, retries=retries, retry_delay=retry_delay,
                              host_desc=host_desc, workers=workers, skip_junk=False)
        r = eng.run_tasks(dfiles)
        out.downloaded += len(r.downloaded)
        out.skipped += len(r.skipped)
        out.failed += list(r.failed)
        out.cancelled = out.cancelled or r.cancelled
        # only files that really arrived: stamping a failed one's old local copy with the server's
        # date would make the next preview call it unchanged
        got = set(r.downloaded)
        _stamp_downloads([t for t in dfiles if t.rel in got], make_remote, cancel)

    ups = [i for i in todo if i.action == 'upload']
    if ups and not cancel.is_set() and not out.cancelled:
        plan = core.Plan()
        dirs = set()
        for i in ups:
            rp = core.rjoin(remote_root, i.rel)
            if i.is_dir:
                dirs.add(rp)
                continue
            lp = os.path.join(local_root, *i.rel.split('/'))
            try:
                st = os.stat(lp)
            except OSError as e:
                out.failed.append((i.rel, str(e)))
                continue
            plan.files.append(core.FileTask(lp, rp, st.st_size, int(st.st_mtime), i.rel))
            plan.total_bytes += st.st_size
        plan.dirs = sorted(dirs, key=lambda d: (d.count('/'), d))
        eng = core.Uploader(make_remote, rep, cancel, retries=retries, retry_delay=retry_delay,
                            host_desc=host_desc, workers=workers, skip_junk=False, safe_overwrite=safe_overwrite)
        r = eng.run_plan(plan, remote_root)
        out.uploaded += len(r.uploaded)
        out.skipped += len(r.skipped)
        out.failed += list(r.failed)
        out.cancelled = out.cancelled or r.cancelled
    return out
