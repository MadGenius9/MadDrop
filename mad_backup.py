"""MadDrop - scheduled backups: copy a server folder to the PC on a timer.

Each run downloads the server folder into a new dated snapshot folder:
    <PC folder>/<job name>_<YYYY-MM-DD_HHMM>/
and the oldest snapshots beyond `keep` are deleted. Jobs live in the settings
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


def run_backup(job: dict, conn: core.ConnectionSettings, rep: core.Reporter,
               cancel: Optional[threading.Event] = None, workers: int = 4) -> Tuple[bool, str]:
    """Download job['remote'] into a new snapshot folder. Returns (ok, one-line result)."""
    base = Path(job['local'])
    base.mkdir(parents=True, exist_ok=True)
    snap = base / f"{safe_name(job['name'])}_{datetime.now().strftime(STAMP)}"
    n = 1
    while snap.exists():
        n += 1
        snap = base / f"{safe_name(job['name'])}_{datetime.now().strftime(STAMP)}-{n}"
    snap.mkdir()
    dl = core.Downloader(lambda: core.make_remote(conn), rep, cancel or threading.Event(), workers=workers,
                         retries=6, conflict_mode='overwrite', host_desc=(conn.host, conn.port, conn.protocol))
    res = dl.run([(core.norm_remote(job['remote']), None, 0)], str(snap))   # file or folder
    if res.cancelled:
        shutil.rmtree(snap, ignore_errors=True)
        return False, 'Cancelled'
    if res.failed:
        # an incomplete copy is not a backup: remove it so it never pushes a good one out
        shutil.rmtree(snap, ignore_errors=True)
        return False, f'{res.summary()} - first problem: {res.failed[0][0]}: {res.failed[0][1]}'
    pruned = prune(job)
    extra = f', removed {pruned} old snapshot(s)' if pruned else ''
    return True, f'{res.summary()} into {snap.name}{extra}'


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
    log_path = core.app_dir() / 'maddrop_backup.log'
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
        job['last_run'] = int(time.time())
        job['last_result'] = ('OK: ' if ok else 'FAILED: ') + msg
        try:
            store.save()
        except OSError:
            pass
        return 0 if ok else 1
