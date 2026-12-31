"""MadDrop - updates from GitHub Releases.

A release on github.com/MadGenius9/MadDrop with tag vX.Y and a zip asset (MadDrop-Windows.zip, holding
the MadDrop folder) is an update. Installing: unzip to a temp folder, then a tiny batch file waits for
MadDrop to close, copies the new files over the old ones (saved sites, passwords and settings live in
separate .json files the release does not contain, so they stay), and starts MadDrop again."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from typing import Callable, Optional

import mod_core as core

REPO = 'MadGenius9/MadDrop'
API_LATEST = f'https://api.github.com/repos/{REPO}/releases/latest'
EXE_NAME = 'MadDrop.exe'
TIMEOUT = 20


def parse_version(text: str) -> tuple:
    nums = re.findall(r'\d+', text or '')
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _get(url: str, accept: str = 'application/vnd.github+json'):
    req = urllib.request.Request(url, headers={'Accept': accept, 'User-Agent': f'MadDrop/{core.APP_VERSION}'})
    return urllib.request.urlopen(req, timeout=TIMEOUT)


def latest() -> Optional[dict]:
    """{'version', 'notes', 'url' (zip asset or ''), 'size', 'page'} of the newest release, or None."""
    try:
        with _get(API_LATEST) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None          # no release published yet
        raise
    assets = data.get('assets') or []
    pick = None
    for a in assets:
        n = a.get('name', '').lower()
        if n.endswith('.zip') and ('win' in n or 'maddrop' in n):
            pick = a
            break
    return {'version': (data.get('tag_name') or '').lstrip('vV'), 'notes': data.get('body') or '',
            'url': pick.get('browser_download_url', '') if pick else '', 'size': pick.get('size', 0) if pick else 0,
            'page': data.get('html_url') or f'https://github.com/{REPO}/releases'}


def describe_error(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 403:
            return 'GitHub says "rate limited" - try again in an hour.'
        return f'GitHub answered {e.code}.'
    if isinstance(e, urllib.error.URLError):
        return f'No connection to GitHub ({e.reason}).'
    return str(e) or type(e).__name__


def can_self_update() -> bool:
    return sys.platform == 'win32' and getattr(sys, 'frozen', False)


def download_and_unpack(info: dict, progress: Callable[[int, int], None] = lambda d, t: None) -> str:
    """Download the release zip and unpack it. Returns the folder that holds MadDrop.exe."""
    work = tempfile.mkdtemp(prefix='maddrop_update_')
    zpath = os.path.join(work, 'update.zip')
    with _get(info['url'], accept='application/octet-stream') as r, open(zpath, 'wb') as fh:
        total = int(r.headers.get('Content-Length') or info.get('size') or 0)
        done = 0
        while True:
            block = r.read(1 << 16)
            if not block:
                break
            fh.write(block)
            done += len(block)
            progress(done, total)
    out = os.path.join(work, 'new')
    with zipfile.ZipFile(zpath) as z:
        for m in z.namelist():
            target = os.path.realpath(os.path.join(out, m))
            if not target.startswith(os.path.realpath(out) + os.sep) and target != os.path.realpath(out):
                raise ValueError('Unsafe path in the update zip')
        z.extractall(out)
    for root, _dirs, files in os.walk(out):
        if EXE_NAME in files:
            return root
    raise FileNotFoundError(f'{EXE_NAME} is not in the update zip')


def install_and_restart(new_folder: str):
    """Hand over to a batch file that waits for this process to end, copies the new files in and
    restarts MadDrop. The caller closes the window right after this returns. If the copy fails, the
    batch file opens the download page as well."""
    here = os.path.dirname(os.path.abspath(sys.executable))
    exe = os.path.join(here, EXE_NAME)
    pid = os.getpid()
    work = os.path.dirname(new_folder)
    bat = os.path.join(work, 'install_update.bat')
    found = os.path.join(work, 'running.txt')

    def q(path: str) -> str:
        return '"' + path.replace('%', '%%') + '"'

    # No pipes and no `timeout`: both need a working console input, which a hidden script may lack.
    with open(bat, 'w', encoding='utf-8', newline='') as fh:
        fh.write('@echo off\r\n'
                 'chcp 65001 >nul\r\n'
                 'set tries=0\r\n'
                 ':wait\r\n'
                 f'tasklist /NH /FI "PID eq {pid}" >{q(found)} 2>nul\r\n'
                 f'findstr /C:" {pid} " {q(found)} >nul || goto copy\r\n'
                 'set /a tries+=1\r\n'
                 f'if %tries% equ 30 taskkill /F /FI "PID eq {pid}" /FI "IMAGENAME eq {EXE_NAME}" >nul 2>nul\r\n'
                 'if %tries% geq 40 goto failed\r\n'
                 'ping -n 2 127.0.0.1 >nul\r\n'
                 'goto wait\r\n'
                 ':copy\r\n'
                 f'robocopy {q(new_folder)} {q(here)} /E /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul\r\n'
                 'if errorlevel 8 goto failed\r\n'
                 'goto start\r\n'
                 ':failed\r\n'
                 f'start "" "https://github.com/{REPO}/releases/latest"\r\n'
                 ':start\r\n'
                 f'start "" {q(exe)}\r\n'
                 'del "%~f0"\r\n')
    # CREATE_NO_WINDOW alone: with DETACHED_PROCESS the script has no console, so Windows opens a
    # visible one for each command in it, and `find` waited there for input for ever.
    # The reset tells the restarted program that it is a new copy, not a child of this one.
    subprocess.Popen(['cmd.exe', '/d', '/c', bat], creationflags=0x08000000, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     cwd=work, env={**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'})
