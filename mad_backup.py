"""MadDrop - scheduled backups: copy a server folder to the PC on a timer.

Each run downloads the server folder into a new dated snapshot folder:
    <PC folder>/<job name>_<YYYY-MM-DD_HHMM>/
and the oldest snapshots beyond `keep` are deleted. A run first downloads into
<name>_<stamp>.partial and renames it only when it is complete, so a run cut short (PC asleep,
MadDrop closed) never counts as a snapshot and never pushes a good one out. Jobs live in the settings
(store.data['settings']['backups']) and run while MadDrop is open; with the Windows Task
Scheduler option they also run when it is closed (MadDrop.exe --backup "<job name>")."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import mod_core as core

STAMP = '%Y-%m-%d_%H%M'
TASK_PREFIX = 'MadDrop backup - '
PARTIAL = '.partial'
STALE_PARTIAL = 24 * 3600     # a .partial folder untouched this long is from a run that died
VANISH_CHECKS = 200           # failed files checked for "deleted on the server meanwhile"


def new_job(name: str, site: str, remote: str, local: str) -> dict:
    return {'id': f'b{int(time.time() * 1000)}', 'name': name, 'site': site, 'remote': remote, 'local': local,
            'mode': 'daily', 'at': '03:00', 'hours': 6, 'keep': 7, 'enabled': True, 'windows_task': False,
            'last_run': 0, 'last_result': ''}


def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]+', '_', name).strip(' .') or 'backup'


def next_run(job: dict, now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now()
    last = datetime.fromtimestamp(job['last_run']) if job.get('last_run') else None
    if job.get('mode') == 'hours':
        if last is None:
            return now
        return last + timedelta(hours=max(1, int(job.get('hours') or 6)))
    try:
        hh, mm = [int(x) for x in str(job.get('at') or '03:00').split(':')[:2]]
    except ValueError:
        hh, mm = 3, 0
    today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if last is None:
        # first time: today's slot if it is still ahead, otherwise tomorrow's
        return today if today >= now - timedelta(minutes=1) else today + timedelta(days=1)
    nxt = last.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= last:
        nxt += timedelta(days=1)
    return nxt


def is_due(job: dict, now: Optional[datetime] = None) -> bool:
    if not job.get('enabled', True):
        return False
    now = now or datetime.now()
    return next_run(job, now) <= now


def snapshots(job: dict) -> List[Path]:
    base = Path(job['local'])
    prefix = safe_name(job['name']) + '_'
    if not base.is_dir():
        return []
    out = [p for p in base.iterdir() if p.is_dir() and p.name.startswith(prefix)
           and re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{4}(-\d+)?', p.name[len(prefix):])]
    return sorted(out, key=lambda p: p.name)


def prune(job: dict) -> int:
    keep = max(1, int(job.get('keep') or 7))
    snaps = snapshots(job)
    gone = 0
    for p in snaps[:-keep]:
        shutil.rmtree(p, ignore_errors=True)
        gone += 1
    return gone


def clean_stale_partials(job: dict) -> int:
    """Remove .partial folders left by runs that died (not touched for a day: a run that is
    still going - the window and the Task Scheduler may both run a job - is left alone)."""
    base = Path(job['local'])
    prefix = safe_name(job['name']) + '_'
    if not base.is_dir():
        return 0
    gone = 0
    for p in base.iterdir():
        try:
            if (p.is_dir() and p.name.startswith(prefix) and p.name.endswith(PARTIAL)
                    and time.time() - p.stat().st_mtime > STALE_PARTIAL):
                shutil.rmtree(p, ignore_errors=True)
                gone += 1
        except OSError:
            continue
    return gone


def _vanished(conn: core.ConnectionSettings, res) -> List[str]:
    """Of the files that failed, which are simply gone from the server now (a log rotated, a
    temp file deleted while the backup ran)? Those are not a reason to throw the backup away."""
    tasks = list(getattr(res, 'failed_tasks', []))[:VANISH_CHECKS]
    if not tasks:
        return []
    out = []
    listings = {}
    r = core.make_remote(conn)
    try:
        r.connect()
        for t in tasks:
            # gone = missing from its folder's listing (a failed stat() can also mean "no permission")
            d, name = t.remote.rsplit('/', 1)
            d = d or '/'
            if d not in listings:
                try:
                    listings[d] = {e.name for e in r.listdir(d)}
                except Exception:
                    listings[d] = None
            if listings[d] is not None and name not in listings[d]:
                out.append(t.rel)
    except Exception:
        return []
    finally:
        try:
            r.close()
        except Exception:
            pass
    return out


def run_backup(job: dict, conn: core.ConnectionSettings, rep: core.Reporter,
               cancel: Optional[threading.Event] = None, workers: int = 4) -> Tuple[bool, str]:
    """Download job['remote'] into a new snapshot folder. Returns (ok, one-line result)."""
    base = Path(job['local'])
    base.mkdir(parents=True, exist_ok=True)
    clean_stale_partials(job)
    snap = base / f"{safe_name(job['name'])}_{datetime.now().strftime(STAMP)}"
    n = 1
    while snap.exists() or Path(str(snap) + PARTIAL).exists():
        n += 1
        snap = base / f"{safe_name(job['name'])}_{datetime.now().strftime(STAMP)}-{n}"
    work = Path(str(snap) + PARTIAL)
    work.mkdir()
    dl = core.Downloader(lambda: core.make_remote(conn), rep, cancel or threading.Event(), workers=workers,
                         retries=6, conflict_mode='overwrite', host_desc=(conn.host, conn.port, conn.protocol))
    res = dl.run([(core.norm_remote(job['remote']), None, 0)], str(work))   # file or folder
    if res.cancelled:
        shutil.rmtree(work, ignore_errors=True)
        return False, 'Cancelled'
    gone = _vanished(conn, res) if res.failed and not res.stopped_early else []
    problems = [f for f in res.failed if f[0] not in gone]
    if problems:
        # an incomplete copy is not a backup: remove it so it never pushes a good one out
        shutil.rmtree(work, ignore_errors=True)
        return False, f'{res.summary()} - first problem: {problems[0][0]}: {problems[0][1]}'
    try:
        os.replace(work, snap)
    except OSError as e:
        shutil.rmtree(work, ignore_errors=True)
        return False, f'Could not finish the snapshot folder {snap.name}: {e}'
    pruned = prune(job)
    extra = f', removed {pruned} old snapshot(s)' if pruned else ''
    if gone:
        rep.log(f'Deleted on the server during the backup (left out): {", ".join(gone[:10])}'
                f'{" …" if len(gone) > 10 else ""}')
        extra += f'; {len(gone)} file(s) were deleted on the server during the backup and are not in it'
    summary = f'{len(res.downloaded)} downloaded' if gone else res.summary()
    return True, f'{summary} into {snap.name}{extra}'


# ------------------------------------------------------------------ Windows Task Scheduler
def task_name(job: dict) -> str:
    return TASK_PREFIX + safe_name(job['name'])


def can_schedule_windows() -> bool:
    return sys.platform == 'win32' and getattr(sys, 'frozen', False)


def install_windows_task(job: dict) -> Tuple[bool, str]:
    exe = sys.executable
    tr = f'"{exe}" --backup "{job["name"]}"'
    if job.get('mode') == 'hours':
        sched = ['/SC', 'HOURLY', '/MO', str(max(1, int(job.get('hours') or 6)))]
    else:
        sched = ['/SC', 'DAILY', '/ST', str(job.get('at') or '03:00')]
    cmd = ['schtasks', '/Create', '/F', '/TN', task_name(job), '/TR', tr] + sched
    return _run(cmd)


def remove_windows_task(job: dict) -> Tuple[bool, str]:
    return _run(['schtasks', '/Delete', '/F', '/TN', task_name(job)])


def _run(cmd) -> Tuple[bool, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                           creationflags=0x08000000 if sys.platform == 'win32' else 0)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout or p.stderr or '').strip()


# ------------------------------------------------------------------ headless run (Task Scheduler)
class _FileReporter(core.Reporter):
    def __init__(self, fh):
        self.fh = fh

    def log(self, msg):
        self.fh.write(f'{datetime.now():%H:%M:%S} {msg}\n')
        self.fh.flush()


def cli(name: str) -> int:
    """MadDrop.exe --backup "<job name>": run one job without the window, log next to the app."""
    import mod_sites
    store = mod_sites.SiteStore()
    jobs = (store.data.get('settings') or {}).get('backups') or []
    job = next((j for j in jobs if j.get('name') == name), None)
    log_path = core.data_dir() / 'maddrop_backup.log'
    with open(log_path, 'a', encoding='utf-8') as fh:
        fh.write(f'\n=== {datetime.now():%Y-%m-%d %H:%M} backup "{name}" ===\n')
        if job is None:
            fh.write('No backup job with that name.\n')
            return 2
        prof = store.get(job['site'])
        if not prof:
            fh.write(f'Saved site "{job["site"]}" not found.\n')
            return 2
        try:
            pw = store.password(job['site']) if store.has_password(job['site']) else ''
        except Exception as e:
            fh.write(f'Saved password could not be read ({e}). Scheduled backups need Windows-encrypted '
                     f'passwords (no master password).\n')
            return 2
        conn = core.ConnectionSettings(prof.get('protocol', 'SFTP'), prof['host'], int(prof.get('port') or 22),
                                       prof.get('username', ''), pw or '', key_file=prof.get('key_file', ''))
        ok, msg = False, ''
        try:
            ok, msg = run_backup(job, conn, _FileReporter(fh))
        except Exception as e:
            msg = core.friendly_error(e, conn.host, conn.port, conn.protocol)
        fh.write(('OK: ' if ok else 'FAILED: ') + msg + '\n')
        _record_result(job, ok, msg)
        return 0 if ok else 1


def _record_result(job: dict, ok: bool, msg: str, store_path: Optional[Path] = None):
    """Save this job's last run. The settings are read again first: a backup can run for hours,
    and saving the copy loaded at the start would undo whatever was changed in the window
    meanwhile (new sites, passwords, other jobs)."""
    import mod_sites
    try:
        store = mod_sites.SiteStore(store_path)
        jobs = (store.data.get('settings') or {}).get('backups') or []
        cur = next((j for j in jobs if j.get('id') == job.get('id')), None)
        if cur is None:
            return          # the job was deleted meanwhile
        cur['last_run'] = int(time.time())
        cur['last_result'] = ('OK: ' if ok else 'FAILED: ') + msg
        store.save()
    except OSError:
        pass
