"""MadDrop - the window. All transfer logic lives in mod_core.py."""
from __future__ import annotations

import collections
import itertools
import json
import ftplib
import os
import posixpath
import queue
import string
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import customtkinter as ctk
from PIL import ImageTk

import mod_core as core
import mod_sites
import mod_sync as sy
import mod_tools as mt
import mad_update
import mad_backup
import moddrop_theme as th
from moddrop_dialogs import EditingDialog, PreviewWindow, SiteManagerDialog, SyncDialog, master_dialog
from moddrop_widgets import (Icons, Pane, Segmented, Toasts, Tooltip, apply_tree_style, choose, prompt, Dialog,
                             conflict_dialog, open_with)

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    _HAVE_DND = True
except Exception:
    TkinterDnD = None
    DND_FILES = 'DND_Files'
    _HAVE_DND = False

_BASES = (ctk.CTk,) + ((TkinterDnD.DnDWrapper,) if _HAVE_DND else ())

HINTS = {
    'Custom': '',
    '7 Days to Die (Host Havoc)': 'Host Havoc: copy the address from the “FTP Info” box in your Game Control Panel '
                                  '(like 167.114.172.201:8821) and paste it above. The port fills itself in. Login = '
                                  'your panel username and password. Panel says “SFTP Info”? Paste it with sftp:// '
                                  'in front.',
    '7 Days to Die (other host)': "Copy the address, port, username and password from your host's panel. Mods go in "
                                  'the “Mods” folder at the top of the server.',
}
CONFLICT_LABELS = {'Always ask': 'ask', 'Overwrite': 'overwrite', 'Skip': 'skip', 'Overwrite if newer': 'newer'}
CONFLICT_NAMES = {v: k for k, v in CONFLICT_LABELS.items()}
DEFAULT_SETTINGS = {'appearance': 'dark', 'game_mods': False, 'reopen_last': False, 'workers': core.DEFAULT_WORKERS,
                    'skip_junk': True, 'conflict': 'ask', 'up_limit_kb': 0, 'down_limit_kb': 0,
                    'check_updates': True, 'skip_version': '', 'editor': 'ask', 'split_x': 0.5, 'split_y': 0,
                    'safe_overwrite': False}
EDITOR_CHOICES = {'Ask every time (pick the program)': 'ask',
                  'Best text editor (Notepad++ / VS Code / Notepad)': 'best',
                  'Windows default program': 'windows', 'Notepad': 'notepad.exe'}


def fmt_speed(bps: float) -> str:
    return f'{bps / 1048576:.1f} MB/s' if bps >= 1048576 else f'{bps / 1024:.0f} KB/s'


def fmt_eta(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def elide(text: str, n: int = 52) -> str:
    return text if len(text) <= n else '…' + text[-(n - 1):]


class _Batch:
    """Everything the workers reported since the window last looked."""
    __slots__ = ('logs', 'events', 'progress', 'overall', 'scan', 'scan_done', 'conns', 'delete')

    def __init__(self):
        self.logs = []
        self.events = []          # (name, status, size) in the order they happened
        self.progress = {}        # name -> (done, total), latest only
        self.overall = None
        self.scan = None
        self.scan_done = None
        self.conns = None
        self.delete = None


class UiReporter(core.Reporter):
    """Thread-safe bridge: worker threads -> Tk main thread. Bound to ONE tab (session).

    Workers only append to a buffer. The first report after a flush posts ONE flush call to
    the window; whatever arrives before the window gets to it rides along. So the window
    does one batch of work per turn of its event loop however fast files go by (11 000
    small files used to send ~60 000 separate messages and froze it for the whole job).
    Because the flush goes through the same queue as everything else, a batch is always
    applied before anything a worker posts after it (such as the end-of-job summary)."""

    def __init__(self, app, sess=None):
        self.app = app
        self.sess = sess or app.sess
        self._lk = threading.Lock()
        self._b = _Batch()
        self._posted = False

    def _add(self, fn):
        with self._lk:
            fn(self._b)
            if self._posted:
                return
            self._posted = True
        self.app.post(self._flush, self.sess)

    def _flush(self):
        with self._lk:
            b, self._b = self._b, _Batch()
            self._posted = False
        self.sess.transfers.apply_batch(b)

    def log(self, message):
        self._add(lambda b: b.logs.append(f"{time.strftime('%H:%M:%S')}  {message}"))

    def file_event(self, name, status, size):
        self._add(lambda b: b.events.append((name, status, size)))

    def file_progress(self, name, done, total):
        self._add(lambda b: b.progress.__setitem__(name, (done, total)))

    def overall_progress(self, done, total, files_done, files_total):
        self._add(lambda b: setattr(b, 'overall', (done, total, files_done, files_total)))

    def scan_progress(self, folders, files, current, skipped):
        self._add(lambda b: setattr(b, 'scan', (folders, files, current, skipped)))

    def scan_done(self, folders, files, skipped):
        self._add(lambda b: setattr(b, 'scan_done', (folders, files, skipped)))

    def connections(self, active, wanted):
        self._add(lambda b: setattr(b, 'conns', (active, wanted)))

    def delete_progress(self, done, total, scanning):
        self._add(lambda b: setattr(b, 'delete', (done, total, scanning)))


class TransferPanel(ctk.CTkFrame):
    MAX_ROWS = 30

    def __init__(self, app, sess=None):
        super().__init__(app, fg_color=th.PANEL, corner_radius=16, border_width=1, border_color=th.BORDER)
        self.app = app
        self.sess = sess
        self.rows = collections.OrderedDict()
        self.current = None
        self.paused = False
        self.samples = collections.deque(maxlen=80)
        self.expanded = True
        self.active = False
        self.scanning = False
        self.conns = (0, 0)
        self.queued = collections.OrderedDict()
        self._q_after = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self, fg_color='transparent')
        head.grid(row=0, column=0, sticky='ew', padx=14, pady=(10, 4))
        self.tabs = Segmented(head, app, ['Transfers', 'Log'], command=self._tab, height=32, width=92)
        self.tabs.set('Transfers')
        self.tabs.pack(side='left')
        self.collapse_btn = ctk.CTkButton(head, text='', width=34, height=30, corner_radius=9, fg_color='transparent',
                                          hover_color=th.PANEL3, image=app.icons.glyph('chev_down', 17),
                                          command=self.toggle)
        self.collapse_btn.pack(side='right')
        Tooltip(self.collapse_btn, 'Collapse / expand')
        self.delete_sw = ctk.CTkSwitch(head, text='Delete extras', variable=app.v_delete, font=app.f_small,
                                       progress_color=th.RUST, text_color=th.MUTED, switch_width=34, switch_height=17,
                                       command=app.on_delete_toggle)
        self.delete_sw.pack(side='right', padx=(8, 12))
        self.sync_sw = ctk.CTkSwitch(head, text='Sync mode', variable=app.v_sync, font=app.f_small,
                                     progress_color=th.ACCENT, text_color=th.MUTED, switch_width=34, switch_height=17,
                                     command=app.on_sync_toggle)
        self.sync_sw.pack(side='right', padx=8)
        self.sync_btn = ctk.CTkButton(head, text='Sync folders…', height=30, corner_radius=9, font=app.f_small,
                                      fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                      image=app.icons.glyph('sync', 15), compound='left', command=app.open_sync)
        self.sync_btn.pack(side='right', padx=(8, 4))
        Tooltip(self.sync_btn, 'Compare a PC folder with a server folder, see what would change, then sync')
        Tooltip(self.sync_sw, 'Skip files that are already on the server (same size and date)')
        Tooltip(self.delete_sw, 'Sync mode only: also remove server files that are not on your PC (asks first)')

        self.body = ctk.CTkFrame(self, fg_color='transparent')
        self.body.grid(row=1, column=0, sticky='nsew', padx=14, pady=(0, 12))
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)

        # transfers view
        self.tview = ctk.CTkFrame(self.body, fg_color='transparent')
        self.tview.grid(row=0, column=0, sticky='nsew')
        self.tview.columnconfigure(0, weight=1)
        self.tview.rowconfigure(2, weight=1)
        top = ctk.CTkFrame(self.tview, fg_color='transparent')
        top.grid(row=0, column=0, sticky='ew')
        top.columnconfigure(0, weight=1)
        self.stats = ctk.CTkLabel(top, text='Idle', font=app.f_base, text_color=th.TEXT, anchor='w')
        self.stats.grid(row=0, column=0, sticky='w')
        self.cancel_btn = ctk.CTkButton(top, text='Cancel', width=84, height=28, corner_radius=9, font=app.f_bold,
                                        fg_color='transparent', border_width=1, border_color=th.DANGER,
                                        text_color=th.DANGER, hover_color=th.PANEL3, state='disabled',
                                        command=app.cancel_job)
        self.cancel_btn.grid(row=0, column=3, rowspan=2, padx=(8, 0))
        self.pause_btn = ctk.CTkButton(top, text='Pause', width=92, height=28, corner_radius=9, font=app.f_bold,
                                       fg_color='transparent', border_width=1, border_color=th.BORDER,
                                       text_color=th.MUTED, hover_color=th.PANEL3, state='disabled',
                                       image=app.icons.glyph('pause', 13), compound='left', command=self.toggle_pause)
        self.pause_btn.grid(row=0, column=2, rowspan=2, padx=(12, 0))
        Tooltip(self.pause_btn, 'Pause this tab\'s transfer (connections stay open). Press again to continue.')
        self.retry_btn = ctk.CTkButton(top, text='Retry failed', width=110, height=28, corner_radius=9,
                                       font=app.f_bold, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                       text_color=th.ACCENT_TEXT, command=self._do_retry)
        self.retry_btn.grid(row=0, column=1, rowspan=2, padx=(12, 0))
        self.retry_btn.grid_remove()
        self._retry_cb = None
        self.failed_count = 0
        self.over_bar = ctk.CTkProgressBar(top, height=10, corner_radius=5, progress_color=th.ACCENT,
                                           fg_color=th.PANEL3)
        self.over_bar.set(0)
        self.over_bar.grid(row=1, column=0, sticky='ew', pady=(6, 6))
        self.scan_lbl = ctk.CTkLabel(self.tview, text='', font=app.f_small, text_color=th.MUTED, anchor='w',
                                     justify='left')
        self.scan_lbl.grid(row=1, column=0, sticky='ew', pady=(0, 4))
        self.scan_lbl.grid_remove()
        self.list = ctk.CTkScrollableFrame(self.tview, height=110, fg_color=th.PANEL2, corner_radius=10)
        self.list.grid(row=2, column=0, sticky='nsew')
        # waiting files: a few compact lines at the bottom of the list
        self.qbox = ctk.CTkFrame(self.list, fg_color='transparent')
        self.qlabels = [ctk.CTkLabel(self.qbox, text='', font=app.f_small, text_color=th.MUTED, anchor='w')
                        for _ in range(4)]
        self.qmore = ctk.CTkLabel(self.qbox, text='', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.idle_lbl = ctk.CTkLabel(self.list, text='Nothing yet. Drag files or folders from the left pane onto the '
                                                     'server, or select them and press Ctrl+U.',
                                     font=app.f_small, text_color=th.MUTED)
        self.idle_lbl.pack(pady=24)
        # "resume unfinished transfer" bar
        self.resume_bar = ctk.CTkFrame(self.tview, fg_color=th.PANEL3, corner_radius=10)
        self.resume_lbl = ctk.CTkLabel(self.resume_bar, text='', font=app.f_small, text_color=th.TEXT, anchor='w')
        self.resume_lbl.pack(side='left', padx=12, pady=6)
        self.resume_dismiss = ctk.CTkButton(self.resume_bar, text='Dismiss', width=70, height=26, corner_radius=8,
                                            font=app.f_small, fg_color='transparent', hover_color=th.BORDER,
                                            text_color=th.MUTED)
        self.resume_dismiss.pack(side='right', padx=(0, 8))
        self.resume_btn = ctk.CTkButton(self.resume_bar, text='Resume', width=80, height=26, corner_radius=8,
                                        font=app.f_bold, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                        text_color=th.ACCENT_TEXT)
        self.resume_btn.pack(side='right', padx=4)

        # log view
        self.lview = ctk.CTkFrame(self.body, fg_color='transparent')
        self.log_box = ctk.CTkTextbox(self.lview, height=110, fg_color=th.PANEL2, text_color=th.TEXT,
                                      font=app.f_mono, corner_radius=10, wrap='word')
        self.log_box.pack(fill='both', expand=True)
        self.log_box.configure(state='disabled')

    def _tab(self, which):
        if which == 'Log':
            self.tview.grid_remove()
            self.lview.grid(row=0, column=0, sticky='nsew')
        else:
            self.lview.grid_remove()
            self.tview.grid(row=0, column=0, sticky='nsew')
        if not self.expanded:
            self.toggle()

    def toggle(self):
        self.expanded = not self.expanded
        if self.expanded:
            self.body.grid(row=1, column=0, sticky='nsew', padx=14, pady=(0, 12))
        else:
            self.body.grid_remove()
        self.collapse_btn.configure(image=self.app.icons.glyph('chev_down' if self.expanded else 'chev_up', 17))
        hook = getattr(self.app, '_on_panel_toggle', None)
        if hook:
            hook(self)

    def toggle_pause(self):
        ctl = self.sess.cancel_event if self.sess is not None else None
        if ctl is None or not self.active:
            return
        if ctl.paused:
            ctl.resume()
            self.paused = False
            self.log('Resumed.')
        else:
            ctl.pause()
            self.paused = True
            self.log('Paused - press Resume to continue. (Servers may drop idle connections after a few '
                     'minutes; MadDrop reconnects and carries on from where it stopped.)')
        self._paint_pause()

    def _paint_pause(self):
        if self.paused:
            self.pause_btn.configure(text='Resume', image=self.app.icons.glyph('play', 13, on_accent=True),
                                     fg_color=th.ACCENT, text_color=th.ACCENT_TEXT, hover_color=th.ACCENT_HOVER,
                                     border_color=th.ACCENT)
            self.stats.configure(text='Paused  ·  ' + self.stats.cget('text').replace('Paused  ·  ', ''),
                                 text_color=th.RUST)
        else:
            self.pause_btn.configure(text='Pause', image=self.app.icons.glyph('pause', 13), fg_color='transparent',
                                     text_color=th.TEXT if self.active else th.MUTED, hover_color=th.PANEL3,
                                     border_color=th.BORDER)

    def show_transfers(self):
        self.tabs.set('Transfers')
        self._tab('Transfers')

    def _clear_rows(self):
        for w in list(self.list.winfo_children()):
            if w is not self.idle_lbl and w is not self.qbox:
                w.destroy()
        self.rows.clear()
        self.idle_lbl.pack_forget()
        self.qbox.pack_forget()

    def scan_progress(self, folders, files, current, skipped):
        if not self.active:
            return
        self.scanning = True
        junk = f'  ·  {skipped} junk skipped' if skipped else ''
        self.scan_lbl.configure(text=f"Scanning…  {folders} folder{'s' if folders != 1 else ''}, "
                                     f"{files} file{'s' if files != 1 else ''} found{junk}\n"
                                     f'(current: {elide(current, 78)})', text_color=th.TEXT)
        self.scan_lbl.grid()

    def scan_done(self, folders, files, skipped):
        self.scanning = False
        junk = (f"  ·  {skipped} junk item{'s' if skipped != 1 else ''} skipped (.git, Thumbs.db …)"
                if skipped else '')
        self.scan_lbl.configure(text=f"Scan complete: {folders} folder{'s' if folders != 1 else ''}, "
                                     f"{files} file{'s' if files != 1 else ''}{junk}", text_color=th.MUTED)
        self.scan_lbl.grid()

    def set_connections(self, active, wanted):
        self.conns = (active, wanted)

    def queue_add(self, name, size):
        self.queued[name] = size
        self._schedule_queue()

    def _schedule_queue(self):
        if self._q_after is None:
            self._q_after = self.after(200, self._draw_queue)

    def _draw_queue(self):
        self._q_after = None
        for lb in self.qlabels:
            lb.pack_forget()
        self.qmore.pack_forget()
        if not self.queued:
            self.qbox.pack_forget()
            return
        self.qbox.pack(side='bottom', fill='x', pady=(2, 2))
        names = list(itertools.islice(self.queued.items(), len(self.qlabels)))
        for lb, (n, sz) in zip(self.qlabels, names):
            lb.configure(text=f'   ○  {elide(n, 60)}   ·   {core.human_size(sz)}  ·  queued')
            lb.pack(fill='x')
        more = len(self.queued) - len(names)
        if more > 0:
            self.qmore.configure(text=f'   + {more} more waiting …')
            self.qmore.pack(fill='x')

    def show_resume(self, text: str, on_resume, on_dismiss):
        self.resume_lbl.configure(text=text)
        self.resume_btn.configure(command=lambda: (self.hide_resume(), on_resume()))
        self.resume_dismiss.configure(command=lambda: (self.hide_resume(), on_dismiss()))
        self.resume_bar.grid(row=3, column=0, sticky='ew', pady=(6, 0))

    def hide_resume(self):
        self.resume_bar.grid_remove()

    def show_retry(self, n: int, cb):
        self._retry_cb = cb
        self.retry_btn.configure(text=f'Retry failed ({n})')
        self.retry_btn.grid()

    def hide_retry(self):
        self._retry_cb = None
        self.retry_btn.grid_remove()

    def _do_retry(self):
        cb, self._retry_cb = self._retry_cb, None
        self.hide_retry()
        if cb:
            cb()

    def show_failures(self, failed: List[Tuple[str, str]], limit: int = 40):
        """After a batch: replace the (rolling) row list with every file that failed and why."""
        self._clear_rows()
        for name, msg in failed[:limit]:
            row = self._make_row('FAILED  ' + name, 0)
            row['icon'].configure(image=self.app.icons.glyph('x', 14, color='#f87171'))
            row['info'].configure(text=elide(msg, 60), text_color='#f87171', width=330)
            row['bar'].configure(progress_color=th.DANGER)
            row['bar'].set(1)
            row['state'] = 'failed'
        if len(failed) > limit:
            ctk.CTkLabel(self.list, text=f'… and {len(failed) - limit} more - the Log tab lists all of them.',
                         font=self.app.f_small, text_color=th.MUTED).pack(pady=4)

    LOG_LINES = 6000

    def log(self, msg: str):
        self.log_lines([f"{time.strftime('%H:%M:%S')}  {msg}"])

    def log_lines(self, lines: List[str]):
        """Append already time-stamped lines in one go (one insert, one scroll)."""
        if not lines:
            return
        if len(lines) > self.LOG_LINES:
            lines = lines[-self.LOG_LINES:]
        self.log_box.configure(state='normal')
        self.log_box.insert('end', '\n'.join(lines) + '\n')
        # keep the log from growing without end
        try:
            n = int(self.log_box.index('end-1c').split('.')[0])
            if n > self.LOG_LINES:
                self.log_box.delete('1.0', f'{n - self.LOG_LINES + 1500}.0')
        except Exception:
            pass
        self.log_box.see('end')
        self.log_box.configure(state='disabled')

    # rows for files that finished inside one batch without ever being drawn as running:
    # only the newest few get a row, the rest only move the counters
    BATCH_DONE_ROWS = 6
    ROW_BUDGET = 0.04

    def apply_batch(self, b: '_Batch'):
        """Apply one batch from UiReporter: a bounded amount of widget work however many files
        it covers."""
        end = time.perf_counter() + self.ROW_BUDGET
        self.log_lines(b.logs)
        if b.conns is not None:
            self.set_connections(*b.conns)
        if b.scan is not None:
            self.scan_progress(*b.scan)
        if b.scan_done is not None:
            self.scan_done(*b.scan_done)
        if b.events:
            final = {}                      # name -> (status, size): where each file ended up
            for name, status, size in b.events:
                if status == 'queued':
                    self.queued[name] = size
                else:
                    final[name] = (status, size)
            if final:
                for name in final:
                    self.queued.pop(name, None)
                fresh = [n for n, (st, _) in final.items() if st != 'start' and n not in self.rows]
                drawn = set(fresh[-self.BATCH_DONE_ROWS:])
                # CTk widgets are slow to (re)draw: stop touching rows once this batch has had its
                # share of time - the counters above the list stay exact either way
                for name, (status, size) in final.items():
                    show = name in self.rows or status == 'start' or name in drawn
                    if show and time.perf_counter() < end:
                        self.file_event(name, status, size)
                    else:
                        if name in self.rows and status != 'start':
                            self.rows[name]['state'] = status    # free the row for reuse
                        if status == 'failed':
                            self.failed_count += 1
            self._schedule_queue()
        for name, (done, total) in b.progress.items():
            r = self.rows.get(name)
            if r is not None and r['state'] == 'run' and time.perf_counter() < end:
                self.file_progress(name, done, total)
        if b.overall is not None:
            self.overall(*b.overall)
        if b.delete is not None:
            self.delete_progress(*b.delete)

    def delete_progress(self, done: int, total: int, scanning: bool):
        if not self.active:
            return
        self.over_bar.set(done / total if total else 0)
        more = '+' if scanning else ''
        txt = f'Deleting …  {done:,} of {total:,}{more} files'
        if scanning:
            txt += '  ·  still finding files'
        if self.conns[0] > 1:
            txt += f'  ·  {self.conns[0]} connections'
        self.stats.configure(text=txt, text_color=th.TEXT)

    def begin(self, title: str):
        self.active = True
        self.samples.clear()
        self.current = None
        self.failed_count = 0
        self.hide_retry()
        self._clear_rows()
        self.queued.clear()
        self.scanning = False
        self.conns = (0, 0)
        self.scan_lbl.grid_remove()
        self.over_bar.configure(progress_color=th.ACCENT)
        self.over_bar.set(0)
        self.stats.configure(text=f'{title} …', text_color=th.TEXT)
        self.cancel_btn.configure(state='normal', border_color=th.DANGER, text_color=th.DANGER)
        self.paused = False
        self.pause_btn.configure(state='normal')
        self._paint_pause()
        self.t0 = time.time()
        self.show_transfers()

    def end(self, summary: str, ok: bool):
        self.active = False
        self.cancel_btn.configure(state='disabled', border_color=th.BORDER, text_color=th.MUTED)
        if self.sess is not None and getattr(self.sess.cancel_event, 'paused', False):
            self.sess.cancel_event.resume()
        self.paused = False
        self._paint_pause()
        self.pause_btn.configure(state='disabled')
        self.stats.configure(text=summary, text_color=th.ACCENT if ok else th.DANGER)
        if ok:
            self.over_bar.set(1)
        else:
            self.over_bar.configure(progress_color=th.DANGER)

    def _make_row(self, name: str, size: int) -> dict:
        """A row at the top of the list. Once the list is full, the oldest finished row's widgets
        are reused (building CTk widgets is the slow part, so rows are not destroyed and rebuilt)."""
        newest = next(reversed(self.rows.values()))['frame'] if self.rows else None
        if len(self.rows) >= self.MAX_ROWS:
            old = next((k for k, v in self.rows.items() if v['state'] != 'run'), None)
            if old is not None:
                row = self.rows.pop(old)
                if row['frame'] is newest:
                    newest = None
                row['icon'].configure(image=self.app.icons.glyph('chev_right', 14, color='#a3e635'))
                row['name'].configure(text=elide(name))
                row['info'].configure(text='', text_color=th.MUTED)
                row['bar'].configure(progress_color=th.ACCENT)
                row['bar'].set(0)
                row.update(size=size, t0=time.time(), state='run')
                if newest is not None:
                    row['frame'].pack(fill='x', before=newest)
                self.rows[name] = row
                return row
        f = ctk.CTkFrame(self.list, fg_color='transparent', height=34)
        f.columnconfigure(1, weight=1)
        icon = ctk.CTkLabel(f, text='', width=22, image=self.app.icons.glyph('chev_right', 14, color='#a3e635'))
        icon.grid(row=0, column=0, padx=(6, 6), pady=(5, 0))
        nm = ctk.CTkLabel(f, text=elide(name), font=self.app.f_small, text_color=th.TEXT, anchor='w')
        nm.grid(row=0, column=1, sticky='w', pady=(5, 0))
        info = ctk.CTkLabel(f, text='', font=self.app.f_small, text_color=th.MUTED, anchor='e', width=190)
        info.grid(row=0, column=2, padx=(6, 8), pady=(5, 0))
        bar = ctk.CTkProgressBar(f, height=5, corner_radius=3, progress_color=th.ACCENT, fg_color=th.PANEL3)
        bar.set(0)
        bar.grid(row=1, column=0, columnspan=3, sticky='ew', padx=8, pady=(2, 5))
        f.pack(fill='x', before=newest) if newest is not None else f.pack(fill='x')
        row = dict(frame=f, icon=icon, name=nm, info=info, bar=bar, size=size, t0=time.time(), state='run')
        self.rows[name] = row
        while len(self.rows) > self.MAX_ROWS:
            old = next((k for k, v in self.rows.items() if v['state'] != 'run' and v is not row), None)
            if old is None:
                break
            self.rows.pop(old)['frame'].destroy()
        return row

    def file_event(self, name, status, size):
        if status == 'queued':
            self.queue_add(name, size)
            return
        if status in ('start', 'skipped', 'done', 'failed') and name in self.queued:
            self.queued.pop(name, None)
            self._schedule_queue()
        if status == 'start':
            self.current = name
            r = self.rows.get(name) or self._make_row(name, size)
            r['info'].configure(text='starting…')
        elif status in ('done', 'skipped', 'failed'):
            r = self.rows.get(name) or self._make_row(name, size)
            glyph, col, label = {'done': ('check', '#4ade80', f'done · {core.human_size(size)}'),
                                 'skipped': ('check', '#8c9890', 'skipped'),
                                 'failed': ('x', '#f87171', 'failed')}[status]
            r['icon'].configure(image=self.app.icons.glyph(glyph, 14, color=col))
            r['info'].configure(text=label, text_color=col)
            r['bar'].set(1 if status != 'failed' else r['bar'].get())
            if status == 'skipped':
                r['bar'].configure(progress_color='#5d6a62')
            if status == 'failed':
                r['bar'].configure(progress_color=th.DANGER)
            r['state'] = status
            if status == 'failed':
                self.failed_count += 1

    def file_progress(self, name, done, total):
        r = self.rows.get(name)
        if r is None:
            r = self._make_row(name, total)
        if r['state'] != 'run':
            return
        r['bar'].set(done / total if total else 1)
        el = max(time.time() - r['t0'], 0.001)
        r['info'].configure(text=f'{core.human_size(done)} / {core.human_size(total)} · {fmt_speed(done / el)}')

    def overall(self, done, total, files_done, files_total):
        now = time.time()
        self.samples.append((now, done))
        self.over_bar.set(done / total if total else 0)
        speed = 0.0
        while len(self.samples) > 2 and now - self.samples[0][0] > 4:
            self.samples.popleft()
        if len(self.samples) >= 2:
            dt = self.samples[-1][0] - self.samples[0][0]
            if dt > 0.05:
                speed = (self.samples[-1][1] - self.samples[0][1]) / dt
        eta = (total - done) / speed if speed > 1 else 0
        plus = '+' if self.scanning else ''
        txt = f'{files_done} / {files_total}{plus} files  ·  {core.human_size(done)} of {core.human_size(total)}{plus}'
        if speed > 1 and done < total:
            txt += f'  ·  {fmt_speed(speed)} combined'
            if not self.scanning:
                txt += f'  ·  ETA {fmt_eta(eta)}'
        if self.active and self.conns[0] > 1:
            txt += f'  ·  {self.conns[0]} connections'
        if self.failed_count:
            txt += f'  ·  {self.failed_count} failed'
        if self.paused:
            self.stats.configure(text='Paused  ·  ' + txt, text_color=th.RUST)
            return
        lim = self.app.limits_text() if hasattr(self.app, 'limits_text') else ''
        if lim:
            txt += f'  ·  {lim}'
        self.stats.configure(text=txt, text_color=th.TEXT)


class ConnectCard(ctk.CTkFrame):
    def __init__(self, app, sess):
        super().__init__(app, fg_color=th.PANEL, corner_radius=20, border_width=1, border_color=th.ACCENT, width=560)
        self.app = app
        self.sess = sess
        self.pack_propagate(True)
        pad = dict(padx=26)
        top = ctk.CTkFrame(self, fg_color='transparent')
        top.pack(fill='x', padx=26, pady=(22, 0))
        ctk.CTkLabel(top, text='', image=ctk.CTkImage(th.draw_logo(96), size=(44, 44))).pack(side='left')
        tt = ctk.CTkFrame(top, fg_color='transparent')
        tt.pack(side='left', padx=14)
        ctk.CTkLabel(tt, text='Quick connect', font=app.f_title, text_color=th.TEXT, anchor='w').pack(anchor='w')
        ctk.CTkLabel(tt, text="Paste the FTP/SFTP address from your host's panel and go.", font=app.f_small,
                     text_color=th.MUTED, anchor='w').pack(anchor='w')
        self.close_btn = ctk.CTkButton(top, text='', width=32, height=32, corner_radius=9, fg_color='transparent',
                                       hover_color=th.PANEL3, image=app.icons.glyph('x', 16), command=app.hide_card)
        self.close_btn.pack(side='right', anchor='n')

        ctk.CTkLabel(self, text='PRESET  (optional)', font=app.f_tiny, text_color=th.MUTED,
                     anchor='w').pack(fill='x', pady=(16, 2), **pad)
        self.preset = ctk.CTkOptionMenu(self, values=list(core.PRESETS), variable=sess.v_preset, height=36,
                                        corner_radius=10, font=app.f_base, dropdown_font=app.f_base,
                                        fg_color=th.PANEL2, button_color=th.PANEL3, button_hover_color=th.BORDER,
                                        text_color=th.TEXT, dropdown_fg_color=th.PANEL2,
                                        dropdown_hover_color=th.PANEL3, dropdown_text_color=th.TEXT,
                                        command=lambda v: app.apply_preset())
        self.preset.pack(fill='x', **pad)

        ctk.CTkLabel(self, text='HOST  (paste ip:port or sftp://ip:port)', font=app.f_tiny, text_color=th.MUTED,
                     anchor='w').pack(fill='x', pady=(12, 2), **pad)
        self.host = ctk.CTkEntry(self, textvariable=sess.v_host, height=40, corner_radius=10, font=app.f_mono,
                                 fg_color=th.PANEL2, border_color=th.BORDER,
                                 placeholder_text='167.114.172.201:8821')
        self.host.pack(fill='x', **pad)
        self.host.bind('<FocusOut>', lambda e: app.normalize_host())
        self.host.bind('<<Paste>>', lambda e: self.after(60, app.normalize_host))
        self.hint = ctk.CTkLabel(self, text='', font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                                 wraplength=500)
        self.hint.pack(fill='x', pady=(4, 0), **pad)

        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x', pady=(10, 0), **pad)
        left = ctk.CTkFrame(row, fg_color='transparent')
        left.pack(side='left')
        ctk.CTkLabel(left, text='PROTOCOL', font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(anchor='w')
        self.proto = Segmented(left, app, core.PROTOCOLS, variable=sess.v_proto, height=36, width=84,
                               command=lambda v: app.on_protocol_change())
        self.proto.pack(anchor='w', pady=(2, 0))
        right = ctk.CTkFrame(row, fg_color='transparent')
        right.pack(side='right')
        ctk.CTkLabel(right, text='PORT', font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(anchor='w')
        ctk.CTkEntry(right, textvariable=sess.v_port, width=96, height=34, corner_radius=10, font=app.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).pack(anchor='w', pady=(2, 0))
        self.proto_row = row

        # SFTP only: private key file (password box then holds the key's passphrase, if it has one)
        self.key_row = ctk.CTkFrame(self, fg_color='transparent')
        ctk.CTkLabel(self.key_row, text='SSH KEY  (optional - leave empty to log in with the password)',
                     font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(fill='x')
        kr = ctk.CTkFrame(self.key_row, fg_color='transparent')
        kr.pack(fill='x', pady=(2, 0))
        self.key_entry = ctk.CTkEntry(kr, textvariable=sess.v_key, height=34, corner_radius=10, font=app.f_small,
                                      fg_color=th.PANEL2, border_color=th.BORDER,
                                      placeholder_text='C:\\Users\\you\\.ssh\\id_ed25519')
        self.key_entry.pack(side='left', fill='x', expand=True)
        ctk.CTkButton(kr, text='Browse…', width=86, height=34, corner_radius=10, font=app.f_small,
                      fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                      image=app.icons.glyph('key', 15), compound='left',
                      command=app.browse_key).pack(side='left', padx=(6, 0))
        self.key_row.pack(fill='x', pady=(10, 0), after=row, **pad)
        sess.v_proto.trace_add('write', lambda *a: self.show_key_row(sess.v_proto.get() == 'SFTP'))

        cols = ctk.CTkFrame(self, fg_color='transparent')
        cols.pack(fill='x', pady=(10, 0), **pad)
        cols.columnconfigure((0, 1), weight=1, uniform='c')
        for i, (label, var, show) in enumerate((('USERNAME', sess.v_user, ''), ('PASSWORD', sess.v_pass, '•'))):
            f = ctk.CTkFrame(cols, fg_color='transparent')
            f.grid(row=0, column=i, sticky='ew', padx=(0, 8) if i == 0 else (8, 0))
            ctk.CTkLabel(f, text=label, font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(fill='x')
            e = ctk.CTkEntry(f, textvariable=var, height=38, corner_radius=10, font=app.f_base, show=show,
                             fg_color=th.PANEL2, border_color=th.BORDER)
            e.pack(fill='x', pady=(2, 0))
            e.bind('<Return>', lambda ev: app.connect())
            if i == 1:
                self.pass_entry = e

        opts = ctk.CTkFrame(self, fg_color='transparent')
        opts.pack(fill='x', pady=(12, 0), **pad)
        ctk.CTkCheckBox(opts, text='Save as site:', variable=sess.v_save_profile, font=app.f_small,
                        fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.TEXT,
                        checkmark_color=th.ACCENT_TEXT, checkbox_width=20, checkbox_height=20,
                        corner_radius=6).pack(side='left')
        ctk.CTkEntry(opts, textvariable=sess.v_profile_name, width=190, height=30, corner_radius=8,
                     font=app.f_small, fg_color=th.PANEL2, border_color=th.BORDER,
                     placeholder_text='My server').pack(side='left', padx=(8, 0))
        self.savepw = ctk.CTkCheckBox(opts, text='Remember password (encrypted)', variable=sess.v_save_pw,
                                      font=app.f_small, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                      text_color=th.MUTED, checkmark_color=th.ACCENT_TEXT, checkbox_width=20,
                                      checkbox_height=20, corner_radius=6, command=app.on_save_pw_toggle)
        self.savepw.pack(side='right')

        self.msg = ctk.CTkLabel(self, text='', font=app.f_small, anchor='w', justify='left', wraplength=500,
                                text_color=th.MUTED)
        self.msg.pack(fill='x', pady=(10, 0), **pad)
        btns = ctk.CTkFrame(self, fg_color='transparent')
        btns.pack(fill='x', pady=(8, 24), **pad)
        self.connect_btn = ctk.CTkButton(btns, text='Connect', height=42, corner_radius=12, font=app.f_head,
                                         fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT,
                                         image=app.icons.glyph('plug', 18, on_accent=True), compound='left',
                                         command=app.connect)
        self.connect_btn.pack(side='right')
        self.test_btn = ctk.CTkButton(btns, text='Test connection', height=42, corner_radius=12, font=app.f_bold,
                                      fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                      command=app.test_conn)
        self.test_btn.pack(side='right', padx=(0, 10))
        self.sites_btn = ctk.CTkButton(btns, text='Sites…', height=42, corner_radius=12, font=app.f_bold,
                                       fg_color='transparent', border_width=1, border_color=th.BORDER,
                                       hover_color=th.PANEL3, text_color=th.TEXT, image=app.icons.glyph('sites', 17),
                                       compound='left', command=app.open_site_manager)
        self.sites_btn.pack(side='left')

    def set_message(self, text: str, kind: str = 'info'):
        col = {'info': th.MUTED, 'ok': th.OK, 'error': th.DANGER, 'busy': th.RUST}[kind]
        self.msg.configure(text=text, text_color=col)

    def show_key_row(self, show: bool):
        if show and not self.key_row.winfo_ismapped():
            self.key_row.pack(fill='x', pady=(10, 0), padx=26, after=self.proto_row)
        elif not show:
            self.key_row.pack_forget()


class SettingsDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, 'Settings', 500)
        body = ctk.CTkScrollableFrame(self, fg_color='transparent', height=min(640, int(app.winfo_height() * 0.72)))
        body.pack(fill='both', expand=True, padx=(22, 8), pady=(20, 8))
        ctk.CTkLabel(body, text='Settings', font=app.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')

        def section(text):
            ctk.CTkLabel(body, text=text, font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(fill='x', pady=(16, 4))
        section('SPEED')
        row = ctk.CTkFrame(body, fg_color='transparent')
        row.pack(fill='x')
        ctk.CTkLabel(row, text='Parallel connections', font=app.f_base, text_color=th.TEXT).pack(side='left')
        self.val = ctk.CTkLabel(row, text=str(app.v_workers.get()), font=app.f_bold, text_color=th.ACCENT, width=30)
        self.val.pack(side='right')
        self.slider = ctk.CTkSlider(body, from_=1, to=core.MAX_WORKERS, number_of_steps=core.MAX_WORKERS - 1,
                                    progress_color=th.ACCENT, button_color=th.ACCENT,
                                    button_hover_color=th.ACCENT_HOVER, command=self._slide)
        self.slider.set(app.v_workers.get())
        self.slider.pack(fill='x', pady=(6, 0))
        ctk.CTkLabel(body, text='More connections move lots of small files much faster (default 3). Some hosts limit '
                                'logins - MadDrop drops back on its own if the server says no. Applies to the next '
                                'transfer.', font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                     wraplength=400).pack(fill='x', pady=(2, 0))
        self.app = app

        section('SPEED LIMIT  (0 = no limit)')
        lim = ctk.CTkFrame(body, fg_color='transparent')
        lim.pack(fill='x')
        self.v_up = tk.StringVar(value=str(app.settings.get('up_limit_kb', 0) or 0))
        self.v_down = tk.StringVar(value=str(app.settings.get('down_limit_kb', 0) or 0))
        for text, var in (('Upload', self.v_up), ('Download', self.v_down)):
            ctk.CTkLabel(lim, text=text, font=app.f_base, text_color=th.TEXT).pack(side='left', padx=(0, 6))
            e = ctk.CTkEntry(lim, textvariable=var, width=80, height=30, corner_radius=8, font=app.f_mono,
                             fg_color=th.PANEL2, border_color=th.BORDER)
            e.pack(side='left')
            ctk.CTkLabel(lim, text='KB/s', font=app.f_small, text_color=th.MUTED).pack(side='left', padx=(4, 18))
            var.trace_add('write', lambda *a: self._limits_changed())
        ctk.CTkLabel(body, text='Handy when an upload would otherwise slow down the game server or your stream. '
                                'Applies right away, even to a transfer that is running. 1024 KB/s = 1 MB/s.',
                     font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                     wraplength=400).pack(fill='x', pady=(4, 0))

        section('TRANSFERS')
        ctk.CTkSwitch(body, text='Skip junk files and folders', variable=app.v_junk, font=app.f_base,
                      progress_color=th.ACCENT, text_color=th.TEXT, command=app.on_settings_changed).pack(anchor='w')
        ctk.CTkLabel(body, text='.git, .svn, .vs, __pycache__, Thumbs.db, desktop.ini, .DS_Store - counted in the summary.',
                     font=app.f_small, wraplength=350, justify='left', text_color=th.MUTED,
                     anchor='w').pack(fill='x', padx=48)
        r2 = ctk.CTkFrame(body, fg_color='transparent')
        r2.pack(fill='x', pady=(14, 0))
        ctk.CTkLabel(r2, text='When a file already exists', font=app.f_base, text_color=th.TEXT).pack(side='left')
        self.conflict_menu = ctk.CTkOptionMenu(r2, values=list(CONFLICT_LABELS), variable=app.v_conflict, width=170,
                                               height=32, fg_color=th.PANEL3, button_color=th.PANEL3,
                                               button_hover_color=th.BORDER, text_color=th.TEXT, font=app.f_base,
                                               command=lambda v: app.on_settings_changed())
        self.conflict_menu.pack(side='right')
        self.v_safe = tk.BooleanVar(value=bool(app.settings.get('safe_overwrite', False)))
        ctk.CTkSwitch(body, text='Safe overwrite (slower)', variable=self.v_safe, font=app.f_base,
                      progress_color=th.ACCENT, text_color=th.TEXT,
                      command=self._safe_toggled).pack(anchor='w', pady=(14, 0))
        ctk.CTkLabel(body, text='Uploads each file under a temporary name and swaps it in once it is complete, so '
                                'a cancel or a dropped connection never leaves the server without the old file '
                                '(for example serverconfig.xml). Costs about two extra steps per file that already '
                                'exists, so big uploads to a far-away server take longer.',
                     font=app.f_small, wraplength=350, justify='left', text_color=th.MUTED,
                     anchor='w').pack(fill='x', padx=48)

        section('APPEARANCE')
        seg = Segmented(body, app, ['Dark', 'Light'], height=36, width=150, command=lambda v: app.set_appearance(v.lower()))
        seg.set(app.settings['appearance'].capitalize())
        seg.pack(anchor='w')
        for text, var, tip in (('Reopen my last server folder on connect', app.v_reopen,
                                'Otherwise you always start at the top folder.'),
                               ('Game mods helper', app.v_check_mod,
                                'Off by default. Adds mod badges to folders and warns when a 7 Days to Die mod has '
                                'ModInfo.xml nested too deep.')):
            ctk.CTkSwitch(body, text=text, variable=var, font=app.f_base, progress_color=th.ACCENT, text_color=th.TEXT,
                          command=app.on_settings_changed).pack(anchor='w', pady=(14, 0))
            ctk.CTkLabel(body, text=tip, font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                         wraplength=350).pack(fill='x', padx=48)
        section('EDIT IN PLACE')
        cur = app.settings.get('editor', '')
        names = list(EDITOR_CHOICES)
        label = next((k for k, v in EDITOR_CHOICES.items() if v == cur), None)
        if label is None:
            label = os.path.basename(cur) or names[0]
            names.append(label)
        names.append('Choose a program…')
        self.v_editor = tk.StringVar(value=label)
        self.editor_menu = ctk.CTkOptionMenu(body, values=names, variable=self.v_editor, height=32,
                                             fg_color=th.PANEL3, button_color=th.PANEL3, button_hover_color=th.BORDER,
                                             text_color=th.TEXT, font=app.f_base, dynamic_resizing=False, width=410,
                                             command=self._editor_picked)
        self.editor_menu.pack(anchor='w')
        ctk.CTkLabel(body, text='What opens a server file when you press Edit (Enter / double-click). "Ask every '
                                'time" shows a list of your programs (Notepad, Notepad++, VS Code …); tick "Always '
                                'use this" there to stop being asked for that kind of file.', font=app.f_small,
                     text_color=th.MUTED, anchor='w', justify='left', wraplength=400).pack(fill='x', pady=(4, 0))
        self.forget_btn = ctk.CTkButton(body, text='', height=30, corner_radius=9, font=app.f_small,
                                        fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                        command=self._forget_programs)
        self._paint_forget()

        section('UPDATES')
        upd = ctk.CTkFrame(body, fg_color='transparent')
        upd.pack(fill='x')
        self.v_check = tk.BooleanVar(value=bool(app.settings.get('check_updates', True)))
        ctk.CTkSwitch(upd, text='Check for updates when MadDrop starts', variable=self.v_check, font=app.f_base,
                      progress_color=th.ACCENT, text_color=th.TEXT,
                      command=self._check_toggled).pack(side='left')
        ctk.CTkButton(body, text='Check for updates now', height=32, corner_radius=9, font=app.f_small,
                      fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                      image=app.icons.glyph('download', 15), compound='left',
                      command=lambda: app.check_updates(manual=True)).pack(anchor='w', pady=(8, 0))
        ctk.CTkLabel(body, text=f'Updates come from github.com/{mad_update.REPO} (Releases). Your sites, '
                                f'passwords and settings are kept.', font=app.f_small, text_color=th.MUTED,
                     anchor='w', justify='left', wraplength=400).pack(fill='x', pady=(4, 0))

        section('SECURITY')
        be = app.store.vault.backend
        ctk.CTkLabel(body, text='Saved passwords are encrypted with Windows (DPAPI): only your Windows account can read them.'
                     if be == 'dpapi' else
                     'Saved passwords are encrypted with your master password (scrypt + AES).',
                     font=app.f_small, text_color=th.MUTED, anchor='w', justify='left', wraplength=400).pack(fill='x')
        if be != 'dpapi':
            ctk.CTkButton(body, text='Set / change master password…', height=32, corner_radius=9, font=app.f_small,
                          fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                          image=app.icons.glyph('key', 15), compound='left',
                          command=app.change_master).pack(anchor='w', pady=(8, 0))
        n_known = len(core.TRUST._load())
        ctk.CTkLabel(body, text=f'Trusted servers: {n_known} (host keys / certificates you confirmed). If a server\'s '
                                f'identity ever changes MadDrop stops and asks before sending anything.',
                     font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                     wraplength=400).pack(fill='x', pady=(10, 0))
        ctk.CTkLabel(body, text=f'Profiles file: {app.store.path}', font=app.f_tiny, text_color=th.MUTED, anchor='w',
                     wraplength=400, justify='left').pack(fill='x', pady=(18, 0))
        ctk.CTkLabel(body, text=f'{th.APP_TITLE} {core.APP_VERSION}', font=app.f_tiny, text_color=th.MUTED,
                     anchor='w').pack(fill='x', pady=(2, 0))
        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x', padx=22, pady=(10, 20))
        ctk.CTkButton(row, text='Done', height=36, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                      hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, command=self.destroy).pack(side='right')

    def _slide(self, value):
        n = int(round(float(value)))
        self.val.configure(text=str(n))
        if n != self.app.v_workers.get():
            self.app.v_workers.set(n)
            self.app.on_settings_changed()

    def _limits_changed(self):
        def num(v):
            try:
                return max(0, int(float(v.get().strip() or 0)))
            except ValueError:
                return None
        up, down = num(self.v_up), num(self.v_down)
        if up is None or down is None:
            return
        self.app.settings['up_limit_kb'] = up
        self.app.settings['down_limit_kb'] = down
        self.app.apply_limits()
        self.app._save_settings()

    def _editor_picked(self, label):
        if label == 'Choose a program…':
            from tkinter import filedialog
            path = filedialog.askopenfilename(parent=self, title='Program to edit server files with',
                                              filetypes=[('Programs', '*.exe'), ('All files', '*.*')])
            if not path:
                cur = self.app.settings.get('editor', '')
                self.v_editor.set(next((k for k, v in EDITOR_CHOICES.items() if v == cur),
                                       os.path.basename(cur) or list(EDITOR_CHOICES)[0]))
                return
            self.app.settings['editor'] = path
            self.v_editor.set(os.path.basename(path))
        else:
            self.app.settings['editor'] = EDITOR_CHOICES.get(label, self.app.settings.get('editor', ''))
        self.app._save_settings()

    def _paint_forget(self):
        by_ext = self.app.settings.get('editor_by_ext') or {}
        if by_ext:
            names = ', '.join(f'{e} → {mt.program_label(c)}' for e, c in sorted(by_ext.items())[:4])
            self.forget_btn.configure(text=f'Ask again for every file type ({names}{" …" if len(by_ext) > 4 else ""})')
            self.forget_btn.pack(anchor='w', pady=(8, 0))
        else:
            self.forget_btn.pack_forget()

    def _forget_programs(self):
        self.app.settings['editor_by_ext'] = {}
        self.app._save_settings()
        self._paint_forget()

    def _safe_toggled(self):
        self.app.settings['safe_overwrite'] = bool(self.v_safe.get())
        self.app._save_settings()

    def _check_toggled(self):
        self.app.settings['check_updates'] = bool(self.v_check.get())
        self.app._save_settings()


class _S:
    """An App attribute that really lives on the current tab (Session)."""
    def __init__(self, name: str):
        self.name = name

    def __get__(self, obj, typ=None):
        return self if obj is None else getattr(obj.sess, self.name)

    def __set__(self, obj, value):
        setattr(obj.sess, self.name, value)


SESSION_ATTRS = ('remote', 'transfers', 'card', 'remote_empty', 'browser', 'browse_lock', 'remote_path',
                 'remote_entries', 'conn', 'connected', 'job', 'cancel_event', 'job_queue', '_conflict_dlg',
                 'v_preset', 'v_profile', 'v_proto', 'v_host', 'v_port', 'v_user', 'v_pass', 'v_save_profile',
                 'v_profile_name', 'v_save_pw', 'v_key')


class Session:
    """Everything that belongs to ONE server tab: its connection, remote pane, log / transfer panel,
    connect form, job state and edit-in-place sessions. The local pane is shared by all tabs."""

    def __init__(self, app, number: int):
        self.app = app
        self.number = number
        self.title = 'New tab'
        self.browser = None
        self.browse_lock = threading.Lock()
        self.remote_path = '/'
        self.remote_entries = {}
        self.conn = None
        self.connected = False
        self.connecting = False
        self.job = None
        self.cancel_event = core.Control()
        self.job_queue = []
        self._conflict_dlg = None
        self.status = ('off', 'Not connected')
        self.job_id = None
        self.card_visible = False
        self.site_name = ''
        self.edit = None
        self.v_preset = tk.StringVar(value='Custom')
        self.v_profile = tk.StringVar(value='')
        self.v_proto = tk.StringVar(value='SFTP')
        self.v_host = tk.StringVar()
        self.v_port = tk.StringVar(value='22')
        self.v_user = tk.StringVar()
        self.v_pass = tk.StringVar()
        self.v_save_profile = tk.BooleanVar(value=False)
        self.v_profile_name = tk.StringVar()
        self.v_save_pw = tk.BooleanVar(value=False)
        self.v_key = tk.StringVar()

        self.remote = Pane(app, 'Server', 'not connected',
                           [('star', 'Bookmarks  (Ctrl+B bookmarks this folder)', app.bookmarks_menu),
                            ('up', 'Up one folder  (Backspace)', app.remote_up),
                            ('refresh', 'Refresh  (F5)', app.remote_refresh),
                            ('newfolder', 'New folder  (Ctrl+N)', app.remote_newfolder),
                            ('rename', 'Rename  (F2)', app.rename_selected),
                            ('eye', 'Preview a file  (Space)', app.preview_selected),
                            ('pencil', 'Edit in place  (Enter / double-click on a file)', app.edit_selected),
                            ('trash', 'Delete from server  (Del)', app.delete_selected)],
                           on_open=app.remote_open, on_go=app.remote_go, on_up=app.remote_up,
                           on_selection=app.on_remote_selection)
        wrap = self.remote.tree.master
        self.remote_empty = ctk.CTkFrame(wrap, fg_color=th.PANEL, corner_radius=12)
        box = ctk.CTkFrame(self.remote_empty, fg_color='transparent')
        box.place(relx=0.5, rely=0.46, anchor='center')
        ctk.CTkLabel(box, text='', image=app.icons.glyph('plug', 44, color='#5d6a62')).pack()
        ctk.CTkLabel(box, text='Not connected', font=app.f_head, text_color=th.TEXT).pack(pady=(10, 0))
        ctk.CTkLabel(box, text='Connect to browse a server and move files.', font=app.f_small,
                     text_color=th.MUTED).pack(pady=(2, 12))
        ctk.CTkButton(box, text='Connect…', height=36, width=130, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                      hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, command=app.show_card).pack()
        self.remote_empty.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.transfers = TransferPanel(app, self)
        self.card = ConnectCard(app, self)

        self.tab = ctk.CTkFrame(app.tabbar, fg_color='transparent', corner_radius=10, height=34, border_width=1,
                                border_color=th.BORDER)
        self.tab_dot = ctk.CTkLabel(self.tab, text='●', font=app.f_small, text_color=th.MUTED, width=16)
        self.tab_dot.pack(side='left', padx=(10, 0))
        self.tab_title = ctk.CTkButton(self.tab, text=self.title, height=28, width=60, corner_radius=8,
                                       font=app.f_small, fg_color='transparent', hover_color=th.PANEL3,
                                       text_color=th.TEXT, border_spacing=2, command=lambda: app.select_session(self))
        self.tab_title.pack(side='left', padx=(0, 0), pady=2)
        self.tab_close = ctk.CTkButton(self.tab, text='', image=app.icons.glyph('x', 12), width=24, height=24,
                                       corner_radius=7, fg_color='transparent', hover_color=th.PANEL3,
                                       command=lambda: app.close_session(self))
        self.tab_close.pack(side='left', padx=(0, 5))
        for w in (self.tab, self.tab_dot):
            w.bind('<Button-1>', lambda e: app.select_session(self), add='+')

    def set_title(self, title: str):
        self.title = title
        self.tab_title.configure(text=elide(title, 22).lstrip('…') if len(title) <= 22 else title[:21] + '…')

    def destroy_widgets(self):
        for w in (self.remote, self.transfers, self.card, self.tab):
            try:
                w.destroy()
            except Exception:
                pass


class App(*_BASES):
    def __init__(self, profile_path: Optional[Path] = None):
        super().__init__()
        th.apply_icon(self)
        self.dnd_ok = False
        if _HAVE_DND:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd_ok = True
            except Exception:
                self.dnd_ok = False
        self.store = mod_sites.SiteStore(profile_path)
        self.job_store = mt.JobStore(Path(profile_path).parent / mt.QUEUE_FILE_NAME if profile_path else None)
        self._tl = threading.local()
        self._ctx = []
        self._main_ident = threading.get_ident()
        self.sessions = []
        self.cur = None
        self._session_no = 0
        self.settings = dict(DEFAULT_SETTINGS)
        self.settings.update(self.store.data.get('settings', {}))
        if not self.settings.get('editor'):
            self.settings['editor'] = 'ask'     # the old default ('' = best editor) now asks
        self.store.data['settings'] = self.settings
        self.apply_limits()
        ctk.set_appearance_mode(self.settings['appearance'])
        self.mode = self.settings['appearance']
        self.title(f'{th.APP_TITLE} {core.APP_VERSION}')
        self.geometry('1380x900')
        self.minsize(1120, 720)
        self.configure(fg_color=th.BG)
        try:
            self.dpi_scale = float(self._get_window_scaling())
        except Exception:
            self.dpi_scale = 1.0
        fam = th.pick_font(self)
        mono = th.pick_mono(self)
        self.f_base = ctk.CTkFont(family=fam, size=13)
        self.f_bold = ctk.CTkFont(family=fam, size=13, weight='bold')
        self.f_small = ctk.CTkFont(family=fam, size=12)
        self.f_tiny = ctk.CTkFont(family=fam, size=10, weight='bold')
        self.f_head = ctk.CTkFont(family=fam, size=15, weight='bold')
        self.f_title = ctk.CTkFont(family=fam, size=19, weight='bold')
        self.f_logo = ctk.CTkFont(family=fam, size=22, weight='bold')
        self.f_mono = ctk.CTkFont(family=mono, size=12)
        self.tk_font = tkfont.Font(family=fam, size=10)
        self.tk_font_small = tkfont.Font(family=fam, size=9, weight='bold')
        self.icons = Icons()
        self.ui_q = queue.Queue()
        self.local_path = ''
        self.local_status = {}
        self.active_pane = 'local'
        self._drag = None
        self._ghost = None
        self._ext_target = None
        self._hover = {}

        self.v_sync = tk.BooleanVar(value=False)
        self.v_delete = tk.BooleanVar(value=False)
        self.v_check_mod = tk.BooleanVar(value=bool(self.settings['game_mods']))
        self.v_reopen = tk.BooleanVar(value=self.settings['reopen_last'])
        self.v_workers = tk.IntVar(value=max(1, min(core.MAX_WORKERS, int(self.settings['workers']))))
        self.v_junk = tk.BooleanVar(value=bool(self.settings['skip_junk']))
        self.v_conflict = tk.StringVar(value=CONFLICT_NAMES.get(self.settings['conflict'], 'Always ask'))
        self.panes = []
        self.compare_on = False
        self._backups_running = set()
        self._backups_dialog = None
        self.toasts = Toasts(self)
        self._build()
        self.new_session(show_card=False)
        apply_tree_style(self, self.mode)
        self._bind_keys()
        self._setup_drag()
        self._setup_external_drop()
        self._drag_ready = True
        self._refresh_profiles()
        self._poll_id = self.after(40, self._poll)
        self.after(300, self._set_icon)
        self.protocol('WM_DELETE_WINDOW', self.on_close)
        start = Path.home() / 'Downloads'
        self.local_go(str(start if start.is_dir() else Path.home()))
        self.apply_preset(first=True)
        self.show_card()
        self.after(250, self._restore_splits)
        self.after(500, self._startup)

    # -- tabs / threads ----------------------------------------------------------------------
    @property
    def sess(self) -> 'Session':
        """The tab the current code is about: the one a worker thread was started for, else the one a
        callback is running for, else the tab on screen."""
        t = getattr(self._tl, 'sess', None)
        if t is not None:
            return t
        if self._ctx and threading.get_ident() == self._main_ident:
            return self._ctx[-1]
        return self.cur

    def using(self, sess: 'Session'):
        """with app.using(tab): ...  - run Tk-thread code as if `tab` were the current one."""
        app = self

        class _Ctx:
            def __enter__(self_):
                app._ctx.append(sess)

            def __exit__(self_, *a):
                app._ctx.pop()
        return _Ctx()

    def spawn(self, fn: Callable, daemon: bool = True) -> threading.Thread:
        """A thread (not started) that remembers which tab it belongs to."""
        sess = self.sess

        def run():
            self._tl.sess = sess
            fn()
        return threading.Thread(target=run, daemon=daemon)

    def post(self, fn: Callable, sess: Optional['Session'] = None):
        """Run fn on the Tk thread, in the context of `sess` (default: the tab this thread is working for)."""
        self.ui_q.put((fn, sess or self.sess))

    POLL_BUDGET = 0.03   # seconds of posted work per turn; then the window gets to redraw and take input

    def _poll(self):
        # Work only through what is queued now, and for at most POLL_BUDGET: items posted
        # meanwhile wait for the next turn instead of keeping the window from ever redrawing.
        end = time.perf_counter() + self.POLL_BUDGET
        n = self.ui_q.qsize()
        more = False
        while True:
            if n <= 0 or time.perf_counter() > end:
                more = not self.ui_q.empty()
                break
            n -= 1
            try:
                fn, sess = self.ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                if sess is not None and sess not in self.sessions:
                    continue
                with self.using(sess or self.cur):
                    fn()
            except tk.TclError:
                if not self.winfo_exists():
                    return
                traceback.print_exc()
            except Exception:
                traceback.print_exc()
        self._poll_id = self.after(10 if more else 40, self._poll)

    def destroy(self):
        try:
            self.after_cancel(self._poll_id)
            self.toasts.clear()
        except Exception:
            pass
        super().destroy()

    def _set_icon(self):
        th.apply_icon(self)

    def choose(self, *a, **k):
        return choose(self, *a, **k)

    def prompt(self, *a, **k):
        return prompt(self, *a, **k)

    def toast(self, title, message='', kind='success'):
        self.toasts.show(title, message, kind)

    # -- layout ------------------------------------------------------------------------------
    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        # header
        hdr = ctk.CTkFrame(self, fg_color=th.PANEL, corner_radius=0, height=64)
        hdr.grid(row=0, column=0, sticky='ew')
        ctk.CTkFrame(hdr, fg_color=th.BORDER, height=1, corner_radius=0).pack(side='bottom', fill='x')
        inner = ctk.CTkFrame(hdr, fg_color='transparent')
        inner.pack(fill='both', expand=True, padx=18)
        ctk.CTkLabel(inner, text='', image=ctk.CTkImage(th.draw_logo(96), size=(38, 38))).pack(side='left', pady=10)
        ctk.CTkLabel(inner, text='Mad', font=self.f_logo, text_color=th.TEXT).pack(side='left', padx=(10, 0))
        ctk.CTkLabel(inner, text='Drop', font=self.f_logo, text_color=th.ACCENT).pack(side='left')
        ctk.CTkLabel(inner, text=f'v{core.APP_VERSION}', font=self.f_small, text_color=th.MUTED).pack(
            side='left', padx=(8, 0), pady=(5, 0))
        self.gear = ctk.CTkButton(inner, text='', image=self.icons.glyph('gear', 19), width=40, height=38,
                                  corner_radius=10, fg_color='transparent', hover_color=th.PANEL3,
                                  command=lambda: SettingsDialog(self).run())
        self.gear.pack(side='right', padx=(6, 0))
        Tooltip(self.gear, 'Settings')
        self.theme_btn = ctk.CTkButton(inner, text='', width=40, height=38, corner_radius=10, fg_color='transparent',
                                       hover_color=th.PANEL3, command=self.toggle_theme,
                                       image=self.icons.glyph('sun', 19))
        self.theme_btn.pack(side='right')
        Tooltip(self.theme_btn, 'Light / dark')
        self.connect_btn = ctk.CTkButton(inner, text='Connect', width=118, height=38, corner_radius=11,
                                         font=self.f_bold, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                         text_color=th.ACCENT_TEXT, command=self.toggle_connect,
                                         image=self.icons.glyph('plug', 17, on_accent=True), compound='left')
        self.connect_btn.pack(side='right', padx=(10, 12))
        self.pill = ctk.CTkFrame(inner, fg_color=th.PANEL2, corner_radius=19, height=38, border_width=1,
                                 border_color=th.BORDER)
        self.pill.pack(side='right', padx=4)
        self.dot = ctk.CTkLabel(self.pill, text='●', font=self.f_base, text_color=th.MUTED, width=18)
        self.dot.pack(side='left', padx=(14, 0), pady=6)
        self.status_lbl = ctk.CTkLabel(self.pill, text='Not connected', font=self.f_small, text_color=th.MUTED)
        self.status_lbl.pack(side='left', padx=(2, 16))
        self.sites_btn = ctk.CTkButton(inner, text='Sites', width=96, height=38, corner_radius=11, font=self.f_bold,
                                       fg_color=th.PANEL2, hover_color=th.PANEL3, text_color=th.TEXT, border_width=1,
                                       border_color=th.BORDER, image=self.icons.glyph('sites', 17), compound='left',
                                       command=self.open_site_manager)
        self.sites_btn.pack(side='right', padx=(0, 10))
        Tooltip(self.sites_btn, 'Site manager: saved servers with folders, notes and encrypted passwords')
        self.backups_btn = ctk.CTkButton(inner, text='', width=40, height=38, corner_radius=10,
                                         fg_color='transparent', hover_color=th.PANEL3,
                                         image=self.icons.glyph('clock', 19), command=self.open_backups)
        self.backups_btn.pack(side='right', padx=(0, 6))
        Tooltip(self.backups_btn, 'Scheduled backups: copy a server folder to your PC on a timer')
        self.edit_pill = ctk.CTkButton(inner, text='', width=130, height=38, corner_radius=19, font=self.f_small,
                                       fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                       image=self.icons.glyph('pencil', 15), compound='left',
                                       command=self.open_editing)
        Tooltip(self.edit_pill, 'Files you opened for editing. Saves are uploaded automatically.')
        # packed last, so a narrow window cuts the tagline and not the buttons
        ctk.CTkLabel(inner, text=th.TAGLINE, font=self.f_small, text_color=th.MUTED).pack(side='left', padx=(14, 0),
                                                                                         pady=(5, 0))

        # tab strip
        self.tabbar = ctk.CTkFrame(self, fg_color='transparent', height=38)
        self.tabbar.grid(row=1, column=0, sticky='ew', padx=16, pady=(10, 0))
        self.plus_btn = ctk.CTkButton(self.tabbar, text='', image=self.icons.glyph('plus', 15), width=34, height=30,
                                      corner_radius=9, fg_color=th.PANEL2, hover_color=th.PANEL3, border_width=1,
                                      border_color=th.BORDER, command=self.plus_menu)
        Tooltip(self.plus_btn, 'New tab  (Ctrl+T)')

        # Resizable layout: drag the gaps to resize. Top/bottom split (file panes | transfers),
        # and inside the top a left/right split (PC pane + buttons | server pane). Sizes are remembered.
        sash = dict(bd=0, sashwidth=10, sashrelief='flat', opaqueresize=True, showhandle=False, borderwidth=0,
                    bg=self._mode_color(th.BG))
        self.vsplit = tk.PanedWindow(self, orient='vertical', **sash)
        self.vsplit.grid(row=2, column=0, sticky='nsew', padx=16, pady=(8, 14))
        main = ctk.CTkFrame(self.vsplit, fg_color=th.BG, corner_radius=0)
        self.main = main
        self.bottom_slot = ctk.CTkFrame(self.vsplit, fg_color=th.BG, corner_radius=0, height=280)
        self.bottom_slot.columnconfigure(0, weight=1)
        self.bottom_slot.rowconfigure(0, weight=1)
        self.vsplit.add(main, minsize=260, stretch='always')
        self.vsplit.add(self.bottom_slot, minsize=58, height=280, stretch='never')
        self.hsplit = tk.PanedWindow(main, orient='horizontal', **sash)
        self.hsplit.pack(fill='both', expand=True)
        self.left_slot = ctk.CTkFrame(self.hsplit, fg_color=th.BG, corner_radius=0)
        self.left_slot.columnconfigure(0, weight=1)
        self.left_slot.rowconfigure(0, weight=1)
        self.remote_slot = ctk.CTkFrame(self.hsplit, fg_color=th.BG, corner_radius=0)
        self.remote_slot.columnconfigure(0, weight=1)
        self.remote_slot.rowconfigure(0, weight=1)
        self.hsplit.add(self.left_slot, minsize=380, stretch='always')
        self.hsplit.add(self.remote_slot, minsize=300, stretch='always')
        for pw in (self.vsplit, self.hsplit):
            pw.bind('<ButtonRelease-1>', lambda e: self.after(10, self._save_splits), add='+')
        self._panel_h = None
        self.local = Pane(self, 'This PC', 'your files',
                          [('home', 'Home / Downloads', self.local_home),
                           ('up', 'Up one folder  (Backspace)', self.local_up),
                           ('refresh', 'Refresh  (F5)', self.local_refresh),
                           ('newfolder', 'New folder', self.local_newfolder)],
                          on_open=self.local_open, on_go=self.local_go, on_up=self.local_up,
                          on_selection=self.on_local_selection)
        self.local.grid(in_=self.left_slot, row=0, column=0, sticky='nsew')
        self.local.lift()
        self.panes = [self.local]
        self._wire_pane('local', self.local)

        # mod badges in the local footer (game mods helper)
        self.badges = ctk.CTkFrame(self.local.footer, fg_color='transparent', height=26)
        self.badges.pack(side='right')

        # middle column: the two big buttons
        mid = ctk.CTkFrame(self.left_slot, fg_color='transparent', width=104)
        mid.grid(row=0, column=1, sticky='ns', padx=(10, 0))
        mid.grid_propagate(False)
        mid.rowconfigure((0, 5), weight=1)
        self.up_btn = ctk.CTkButton(mid, text='Upload', image=self.icons.glyph('arrow_right', 26, on_accent=True),
                                    compound='top', width=92, height=92, corner_radius=22, font=self.f_bold,
                                    fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT,
                                    command=self.upload_selected)
        self.up_btn.grid(row=1, column=0, pady=(0, 12))
        self.down_btn = ctk.CTkButton(mid, text='Download', image=self.icons.glyph('arrow_left', 26), compound='top',
                                      width=92, height=92, corner_radius=22, font=self.f_bold, fg_color=th.PANEL,
                                      hover_color=th.PANEL3, text_color=th.TEXT, border_width=1,
                                      border_color=th.BORDER, command=self.download_selected)
        self.down_btn.grid(row=2, column=0)
        self.cmp_btn = ctk.CTkButton(mid, text='Compare', image=self.icons.glyph('compare', 16), compound='left',
                                     width=92, height=34, corner_radius=11, font=self.f_small, fg_color='transparent',
                                     hover_color=th.PANEL3, text_color=th.TEXT, border_width=1, border_color=th.BORDER,
                                     command=self.toggle_compare)
        self.cmp_btn.grid(row=3, column=0, pady=(14, 0))
        self.cmp_lbl = ctk.CTkLabel(mid, text='', font=self.f_tiny, text_color=th.MUTED, justify='center')
        self.cmp_lbl.grid(row=4, column=0, pady=(6, 0))
        Tooltip(self.cmp_btn, 'Compare the two folders  (Ctrl+K)\nYellow = only on that side,  red = size differs,  '
                              'green = newer on that side')
        Tooltip(self.up_btn, 'Upload selected PC items to the current server folder  (Ctrl+U)')
        Tooltip(self.down_btn, 'Download selected server items to the current PC folder  (Ctrl+D)')

    def _wire_pane(self, name, pane):
        pane.tree.bind('<FocusIn>', lambda e, n=name: setattr(self, 'active_pane', n), add='+')
        pane.tree.bind('<Button-1>', lambda e, n=name: setattr(self, 'active_pane', n), add='+')
        pane.tree.bind('<Motion>', lambda e, n=name, p=pane: self._hover_row(n, p, e), add='+')
        pane.tree.bind('<Leave>', lambda e, n=name, p=pane: self._hover_row(n, p, None), add='+')
        pane.tree.bind('<Button-3>', lambda e, n=name, p=pane: self._context_menu(n, p, e), add='+')
        pane.tree.bind('<Shift-F10>', lambda e, n=name, p=pane: self._context_menu(n, p, None), add='+')
        try:
            # the Menu key on the keyboard (Windows only)
            pane.tree.bind('<App>', lambda e, n=name, p=pane: self._context_menu(n, p, None), add='+')
        except tk.TclError:
            pass

    def new_session(self, show_card: bool = True) -> 'Session':
        self._session_no += 1
        sess = Session(self, self._session_no)
        self.sessions.append(sess)
        self.panes.append(sess.remote)
        self._wire_pane('remote', sess.remote)
        sess.remote.tree.bind('<space>', lambda e: (self.preview_selected(), 'break')[1], add='+')
        if getattr(self, '_drag_ready', False):
            self._drag_bind(sess.remote)
            self._ext_bind_session(sess)
        self.select_session(sess)
        self._layout_tabs()
        apply_tree_style(self, self.mode)
        with self.using(sess):
            self.apply_preset(first=True)
        if show_card:
            self.show_card()
        return sess

    def _layout_tabs(self):
        for w in self.tabbar.winfo_children():
            w.pack_forget()
        for sess in self.sessions:
            sess.tab.pack(side='left', padx=(0, 6))
        self.plus_btn.pack(side='left', padx=(2, 0))
        self._paint_tabs()

    def _paint_tabs(self):
        for sess in self.sessions:
            cur = sess is self.cur
            sess.tab.configure(fg_color=th.PANEL3 if cur else 'transparent',
                               border_color=th.ACCENT if cur else th.BORDER)
            sess.tab_dot.configure(text_color={'ok': th.ACCENT, 'busy': th.RUST, 'off': th.MUTED,
                                               'err': th.DANGER}.get(sess.status[0], th.MUTED))
            sess.tab_close.configure(state='normal')
        self._update_edit_indicator()

    def select_session(self, sess: 'Session'):
        if sess is self.cur and sess.remote.winfo_manager():
            return
        self._flush_theme()       # the tab about to show may still have widgets in the old colours
        old = self.cur
        if old is not None and old is not sess:
            old.remote.grid_remove()
            old.transfers.grid_remove()
            old.card_visible = bool(old.card.winfo_ismapped())
            old.card.place_forget()
        self.cur = sess
        sess.remote.grid(in_=self.remote_slot, row=0, column=0, sticky='nsew')
        sess.remote.lift()
        sess.transfers.grid(in_=self.bottom_slot, row=0, column=0, sticky='nsew')
        sess.transfers.lift()
        if sess.card_visible and old is not sess:
            sess.card.place(relx=0.5, rely=0.5, anchor='center')
            sess.card.lift()
        self._paint_tabs()
        self._refresh_header()

    def _refresh_header(self):
        """Header connect button + status pill always describe the tab on screen."""
        sess = self.cur
        if sess is None:
            return
        kind, text = sess.status
        self.dot.configure(text_color={'ok': th.ACCENT, 'busy': th.RUST, 'off': th.MUTED,
                                       'err': th.DANGER}.get(kind, th.MUTED))
        self.status_lbl.configure(text=text, text_color=th.TEXT if kind != 'off' else th.MUTED)
        if sess.connected:
            self.connect_btn.configure(text='Disconnect', fg_color=th.PANEL3, hover_color=th.BORDER,
                                       text_color=th.TEXT, image=self.icons.glyph('x', 16))
        else:
            self.connect_btn.configure(text='Connect', fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                       text_color=th.ACCENT_TEXT, image=self.icons.glyph('plug', 17, on_accent=True))

    def close_session(self, sess: 'Session'):
        if sess.job and sess.job.is_alive() or sess.job_queue:
            if not self.choose('Close this tab?', 'A transfer is still running in this tab. Closing the tab stops it.',
                               [('Keep', False, 'plain'), ('Close tab', True, 'danger')], icon='warn'):
                return
            sess.cancel_event.set()
        n = sess.edit.count if sess.edit else 0
        if n:
            if not self.choose('Close this tab?',
                               f"{n} file{'s are' if n != 1 else ' is'} still being edited from this server. Closing "
                               f'the tab stops watching them, so later saves are NOT uploaded.',
                               [('Keep', False, 'plain'), ('Close tab', True, 'danger')], icon='warn'):
                return
        if sess.edit:
            sess.edit.stop_all()
        if len(self.sessions) == 1:
            with self.using(sess):
                if sess.connected:
                    self.disconnect()
                self.show_card()
            return
        idx = self.sessions.index(sess)
        self.sessions.remove(sess)
        self.panes.remove(sess.remote)
        b, sess.browser = sess.browser, None
        if b:
            threading.Thread(target=b.close, daemon=True).start()
        was = sess is self.cur
        sess.destroy_widgets()
        if was:
            self.cur = None
            self.select_session(self.sessions[min(idx, len(self.sessions) - 1)])
        self._layout_tabs()

    def plus_menu(self):
        m = tk.Menu(self, tearoff=0, bg='#1a1f1c', fg='#e7ece8', activebackground='#a3e635',
                    activeforeground='#0b0f0a', bd=0, font=self.tk_font)
        m.add_command(label='  Quick connect (new tab)', command=lambda: self.new_session(show_card=True))
        m.add_command(label='  Site manager…', command=lambda: self.open_site_manager(new_tab=True))
        x = self.plus_btn.winfo_rootx()
        y = self.plus_btn.winfo_rooty() + self.plus_btn.winfo_height() + 2
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    # -- settings ----------------------------------------------------------------------------
    THEME_BATCH = 40      # hidden widgets recoloured per idle moment after a light/dark switch

    def _switch_ctk_mode(self, mode: str):
        """ctk.set_appearance_mode, visible widgets first. CustomTkinter redraws every widget of
        every tab in one go, which grows with each open tab; here the widgets on screen are done at
        once (the switch looks instant) and the hidden ones (other tabs, panels not shown) follow
        in small batches while the window is idle. Showing a tab finishes them first."""
        self._flush_theme()
        try:
            from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import \
                AppearanceModeTracker as T
            callbacks = list(T.callback_list)
        except Exception:
            ctk.set_appearance_mode(mode)
            return
        T.appearance_mode_set_by = 'user'
        T.appearance_mode = 1 if mode == 'dark' else 0
        name = 'Dark' if mode == 'dark' else 'Light'
        later = []
        for cb in callbacks:
            w = getattr(cb, '__self__', None)
            try:
                shown = w is None or not hasattr(w, 'winfo_viewable') or bool(w.winfo_viewable())
            except Exception:
                shown = True
            if shown:
                try:
                    cb(name)
                except Exception:
                    pass
            else:
                later.append(cb)
        self._theme_later = (name, later)
        if later:
            self._theme_job = self.after(1, self._theme_step)

    def _theme_step(self):
        self._theme_job = None
        name, later = getattr(self, '_theme_later', ('', []))
        batch, rest = later[:self.THEME_BATCH], later[self.THEME_BATCH:]
        for cb in batch:
            try:
                cb(name)
            except Exception:
                pass
        self._theme_later = (name, rest)
        if rest:
            self._theme_job = self.after(1, self._theme_step)

    def _flush_theme(self):
        """Recolour whatever a light/dark switch left for later - now."""
        job = getattr(self, '_theme_job', None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
            self._theme_job = None
        name, later = getattr(self, '_theme_later', ('', []))
        self._theme_later = (name, [])
        for cb in later:
            try:
                cb(name)
            except Exception:
                pass

    def set_appearance(self, mode: str):
        self.mode = mode
        self.settings['appearance'] = mode
        self._switch_ctk_mode(mode)
        apply_tree_style(self, mode)
        # on Windows CustomTkinter hides and re-shows the window to recolour its title bar
        th.apply_icon(self)
        self.theme_btn.configure(image=self.icons.glyph('sun' if mode == 'dark' else 'moon', 19))
        self._save_settings()
        # The file lists need no reload: their colours are ttk styles and tags, which
        # apply_tree_style has just updated in place, and the icons are the same in both modes.
        # (Reloading read the PC folder from disk again and rebuilt every row of every tab.)
        self._paint_tabs()
        for pw in (self.vsplit, self.hsplit):
            pw.configure(bg=self._mode_color(th.BG))

    def toggle_theme(self):
        self.set_appearance('light' if self.mode == 'dark' else 'dark')

    def on_settings_changed(self):
        self.settings['game_mods'] = bool(self.v_check_mod.get())
        self.settings['reopen_last'] = bool(self.v_reopen.get())
        self.settings['workers'] = int(self.v_workers.get())
        self.settings['skip_junk'] = bool(self.v_junk.get())
        self.settings['conflict'] = CONFLICT_LABELS.get(self.v_conflict.get(), 'ask')
        self._save_settings()
        self.local_refresh()

    def _save_settings(self):
        try:
            self.store.save()
        except OSError:
            pass

    def _bind_keys(self):
        def guard(fn):
            def h(e):
                w = self.focus_get()
                if w is not None and w.winfo_class() in ('Entry', 'Text', 'TEntry'):
                    return None
                fn()
                return 'break'
            return h
        self.bind('<F5>', lambda e: self._refresh_active())
        self.bind('<BackSpace>', guard(lambda: self._up_active()))
        self.bind('<Delete>', guard(self._delete_key))
        self.bind('<Control-a>', guard(lambda: self._active().select_all()))
        self.bind('<Control-A>', guard(lambda: self._active().select_all()))
        self.bind('<F2>', guard(self.rename_selected))
        self.bind('<Control-u>', lambda e: self.upload_selected())
        self.bind('<Control-d>', lambda e: self.download_selected())
        self.bind('<Control-n>', lambda e: self.remote_newfolder())
        self.bind('<Control-t>', lambda e: self.new_session(show_card=True))
        self.bind('<Control-k>', lambda e: self.toggle_compare())
        self.bind('<Control-b>', lambda e: self.bookmark_here())
        self.bind('<Control-w>', lambda e: self.close_session(self.cur))
        self.bind('<Control-Tab>', lambda e: self.select_session(
            self.sessions[(self.sessions.index(self.cur) + 1) % len(self.sessions)]))
        self.bind('<Control-l>', lambda e: (self._active().path_entry.focus_set(),
                                            self._active().path_entry.select_range(0, 'end')))
        self.bind('<Escape>', lambda e: self.hide_card() if self.card.winfo_ismapped() else None)

    def _active(self) -> Pane:
        return self.remote if self.active_pane == 'remote' else self.local

    def _refresh_active(self):
        (self.remote_refresh if self.active_pane == 'remote' else self.local_refresh)()

    def _up_active(self):
        (self.remote_up if self.active_pane == 'remote' else self.local_up)()

    def _delete_key(self):
        if self.active_pane == 'remote':
            self.delete_selected()
        else:
            self.local_delete(self.local_selected_paths())

    def _hover_row(self, name, pane, event):
        prev = self._hover.get(name)
        row = pane.tree.identify_row(event.y) if event is not None else ''
        if row == prev:
            return
        c = th.TREE[self.mode]
        if prev and pane.tree.exists(prev):
            tags = [t for t in pane.tree.item(prev, 'tags') if t != 'hover']
            pane.tree.item(prev, tags=tags)
        if row:
            pane.tree.tag_configure('hover', background='#1d2420' if self.mode == 'dark' else '#eaf0ea')
            pane.tree.item(row, tags=list(pane.tree.item(row, 'tags')) + ['hover'])
        self._hover[name] = row or None

    # -- connect card ------------------------------------------------------------------------
    def show_card(self):
        self.sess.card_visible = True
        self.card.place(relx=0.5, rely=0.5, anchor='center')
        self.card.lift()
        self.card.set_message('')
        self.after(100, lambda: self.card.host.focus_set())

    def hide_card(self):
        self.sess.card_visible = False
        self.card.place_forget()

    def apply_preset(self, first=False):
        p = core.PRESETS.get(self.v_preset.get(), core.PRESETS['Custom'])
        self.v_proto.set(p['protocol'])
        self.v_port.set(str(p['port']))
        self.card.hint.configure(text=HINTS.get(self.v_preset.get(), ''))
        self.on_settings_changed()

    def on_protocol_change(self):
        try:
            cur = int(self.v_port.get())
        except ValueError:
            cur = None
        if cur in core.DEFAULT_PORTS.values() or cur is None:
            self.v_port.set(str(core.DEFAULT_PORTS[self.v_proto.get()]))

    def normalize_host(self):
        text = self.v_host.get()
        if not text.strip():
            return
        host, port, proto = core.parse_host_input(text)
        if host != text:
            self.v_host.set(host)
        if proto:
            self.v_proto.set(proto)
        if port:
            self.v_port.set(str(port))
        elif proto:
            self.on_protocol_change()
        if port or proto or host != text.strip():
            bits = [host] + ([proto] if proto else []) + ([f'port {port}'] if port else [])
            self.card.set_message('Read from your pasted address: ' + ' · '.join(bits), 'ok')

    # -- passwords ---------------------------------------------------------------------------
    def ask_master(self, mode: str) -> Optional[str]:
        """The master-password prompt (a method so tests can replace it)."""
        return master_dialog(self, mode)

    def ensure_vault(self, create: bool = False) -> bool:
        """True when passwords can be encrypted / decrypted right now. Windows: always (DPAPI).
        Elsewhere: asks for the master password (or, with create=True, asks to choose one)."""
        v = self.store.vault
        if v.unlocked:
            return True
        if v.has_master:
            for _ in range(3):
                pw = self.ask_master('unlock')
                if pw is None:
                    return False
                if v.unlock(pw):
                    return True
                self.toast('Wrong master password', 'Try again.', 'error')
            return False
        if not create:
            return False
        pw = self.ask_master('create')
        if not pw:
            return False
        try:
            v.set_master(pw)
            self.store.save()
        except mod_sites.VaultError as e:
            self.toast('Could not set the master password', str(e), 'error')
            return False
        return True

    def change_master(self):
        v = self.store.vault
        if not v.uses_master:
            return
        if v.has_master and not v.unlocked and not self.ensure_vault():
            return
        pw = self.ask_master('create')
        if not pw:
            return
        try:
            old = {n: self.store.password(n) for n in self.store.names() if self.store.has_password(n)}
            v.set_master(pw)
            for n, plain in old.items():
                self.store.data['profiles'][n]['password_enc'] = v.encrypt(plain or '')
            self.store.save()
        except mod_sites.VaultError as e:
            self.toast('Could not change the master password', str(e), 'error')
            return
        self.toast('Master password changed', f'{len(old)} saved password(s) re-encrypted.', 'success')

    def _startup(self):
        """Once, after the window is up: encrypt old plain-text passwords, then offer unfinished transfers."""
        try:
            if self.store.plain_count():
                v = self.store.vault
                if v.uses_master and not v.unlocked:
                    msg = ('Old versions saved passwords as plain text. MadDrop now encrypts them. '
                           + ('Enter your master password to do that now.' if v.has_master
                              else 'Choose a master password to encrypt them (you type it once per session).'))
                    if self.choose('Encrypt your saved passwords', msg,
                                   [('Later', False, 'plain'), ('Continue', True, 'accent')], icon='warn'):
                        self.ensure_vault(create=True)
                n = self.store.migrate_plaintext()
                if n:
                    how = 'Windows (DPAPI)' if self.store.vault.backend == 'dpapi' else 'your master password'
                    self.toast('Saved passwords encrypted',
                               f"{n} password{'s were' if n != 1 else ' was'} locked with {how}; the plain text is gone.",
                               'success')
        except Exception:
            traceback.print_exc()
        try:
            self._offer_resume()
        except Exception:
            traceback.print_exc()
        if ADOPTED:
            self.toast('Your saved sites came along', f'Copied your sites, passwords and settings from {ADOPTED}. '
                       f'From now on they are kept in {core.data_dir()}, so new versions find them '
                       f'wherever you unzip them.', 'success')
        if self.settings.get('check_updates', True):
            self.after(4000, lambda: self.check_updates(manual=False))
        self._backup_after = self.after(20000, self._backup_tick)

    # -- sites -------------------------------------------------------------------------------
    def collect(self) -> Optional[core.ConnectionSettings]:
        self.normalize_host()
        host = self.v_host.get().strip()
        if not host:
            self.card.set_message('Enter the host address from your server panel.', 'error')
            return None
        try:
            port = int(self.v_port.get())
            if not 0 < port < 65536:
                raise ValueError
        except ValueError:
            self.card.set_message('The port must be a number such as 21, 22 or 8821.', 'error')
            return None
        key = self.v_key.get().strip() if self.v_proto.get() == 'SFTP' else ''
        return core.ConnectionSettings(self.v_proto.get(), host, port, self.v_user.get().strip(), self.v_pass.get(),
                                       key_file=key)

    def _refresh_profiles(self):
        """Kept for the dialogs: the saved-site list now lives in the Site manager."""
        return

    def open_site_manager(self, new_tab: bool = False):
        dlg = SiteManagerDialog(self)
        dlg.new_tab = new_tab
        return dlg

    def on_profile_selected(self, name):
        """Load a saved site into the current tab's form, and connect when its password is saved."""
        prof = self.store.get(name)
        if not prof:
            return
        self._load_site(name, prof)
        if self.connected:
            self.disconnect()
        if self.store.has_password(name) and self._site_password(name) is not None:
            self.connect()
            return
        self.show_card()
        self.after(150, lambda: self.card.pass_entry.focus_set())

    def _site_password(self, name: str) -> Optional[str]:
        """The decrypted saved password for a site ('' if none) or None if it could not be read."""
        if not self.store.has_password(name):
            return ''
        try:
            if not self.ensure_vault():
                return None
            return self.store.password(name)
        except mod_sites.VaultError as e:
            self.toast('Saved password unreadable', str(e), 'error')
            return None

    def _load_site(self, name, prof, password=None):
        self.v_profile.set(name)
        preset = prof.get('preset') if prof.get('preset') in core.PRESETS else 'Custom'
        self.v_preset.set(preset)
        self.card.hint.configure(text=HINTS.get(preset, ''))
        self.v_proto.set(prof.get('protocol', 'SFTP'))
        self.v_host.set(prof.get('host', ''))
        self.v_port.set(str(prof.get('port', core.DEFAULT_PORTS[self.v_proto.get()])))
        self.v_user.set(prof.get('username', ''))
        self.v_key.set(prof.get('key_file', ''))
        pw = password if password is not None else self._site_password(name) or ''
        self.v_pass.set(pw)
        self.v_save_pw.set(self.store.has_password(name))
        self.v_save_profile.set(True)
        self.v_profile_name.set(name)
        self.sess.site_name = name
        ld = prof.get('local_dir')
        if ld and os.path.isdir(ld):
            self.local_go(ld)
        else:
            self.local_refresh()

    def connect_site(self, name: str, password: Optional[str] = None, new_tab: bool = False):
        """Open a saved site (used by the Site manager and the site importer). A tab that is already
        connected to something else is kept: the site opens in a new tab."""
        prof = self.store.get(name)
        if not prof:
            return
        if new_tab or self.sess.connected or self.sess.connecting:
            self.new_session(show_card=False)
        self._load_site(name, prof, password=password)
        if self.v_pass.get() or not self.store.has_password(name) or self.v_key.get().strip():
            self.connect()
        else:
            self.show_card()
            self.after(150, lambda: self.card.pass_entry.focus_set())

    def _save_profile_now(self, s: core.ConnectionSettings):
        name = self.v_profile_name.get().strip() or s.host
        old = self.store.get(name)
        prof = {'preset': self.v_preset.get(), 'protocol': s.protocol, 'host': s.host, 'port': s.port,
                'username': s.username, 'last_remote_path': old.get('last_remote_path', ''),
                'folder': old.get('folder', ''), 'notes': old.get('notes', ''), 'local_dir': old.get('local_dir', ''),
                'remote_dir': old.get('remote_dir', ''), 'key_file': self.v_key.get().strip()}
        saved_pw = False
        try:
            if self.v_save_pw.get() and s.password and self.ensure_vault(create=True):
                self.store.put_site(name, prof, password=s.password)
                saved_pw = True
            else:
                self.store.put_site(name, prof, keep_password=self.v_save_pw.get())
                if not self.v_save_pw.get():
                    self.store.forget_password(name)
                saved_pw = self.store.has_password(name)
        except (OSError, mod_sites.VaultError) as e:
            self.toast('Could not save site', str(e), 'error')
            return
        self.v_profile.set(name)
        self.sess.site_name = name
        self.transfers.log(f"Site '{name}' saved" + (' (password encrypted).' if saved_pw else '.'))

    def on_save_pw_toggle(self):
        if self.v_save_pw.get() and not self.ensure_vault(create=True):
            self.v_save_pw.set(False)

    # -- connection --------------------------------------------------------------------------
    def test_conn(self):
        s = self.collect()
        if not s:
            return
        self.card.set_message(f'Testing {s.protocol} connection to {s.host}:{s.port} …', 'busy')

        def work():
            try:
                ok, msg = core.test_connection(s)
            except core.TrustError as te:
                self.post(lambda te=te: self._trust_prompt(te, self.test_conn))
                return
            self.post(lambda: self.card.set_message(msg, 'ok' if ok else 'error'))
        self.spawn(work).start()

    def toggle_connect(self):
        if self.connected:
            self.disconnect()
        else:
            self.show_card()

    def _set_status(self, kind: str, text: str):
        sess = self.sess
        sess.status = (kind, text)
        if sess is self.cur:
            self._refresh_header()
        self._paint_tabs()

    def connect(self):
        s = self.collect()
        if not s:
            return
        sess = self.sess
        self.conn = s
        sess.connecting = True
        self.card.connect_btn.configure(state='disabled', text='Connecting…')
        self.card.set_message('', 'info')
        self._set_status('busy', f'Connecting to {s.host}…')
        sess.set_title(self.v_profile_name.get().strip() or s.host)
        self.transfers.log(f'Connecting ({s.protocol}) to {s.host}:{s.port} …')
        site = self.store.get(self.v_profile.get()) if self.v_profile.get() else {}
        want_last = self.v_reopen.get() and site.get('last_remote_path')
        default_dir = site.get('remote_dir')

        def work():
            with self.browse_lock:
                try:
                    r = core.make_remote(s)
                    r.log = lambda m: self.post(lambda m=m: self.transfers.log(m), sess)
                    r.connect()
                    start = r.pwd()
                    for cand in (want_last, default_dir):
                        if not cand:
                            continue
                        try:
                            if r.is_dir(cand):
                                start = core.norm_remote(cand)
                                break
                        except Exception:
                            pass
                    entries = r.listdir(start)
                    self.browser = r
                    self.post(lambda: self._connected(start, entries))
                except core.TrustError as te:
                    self.post(lambda te=te: self._trust_prompt(te, self.connect))
                except Exception as e:
                    msg = core.friendly_error(e, s.host, s.port, s.protocol)
                    self.post(lambda: self._connect_failed(msg))
        self.spawn(work).start()

    def _connect_failed(self, msg):
        self.sess.connecting = False
        self.card.connect_btn.configure(state='normal', text='Connect')
        self.card.set_message(msg, 'error')
        self._set_status('off', 'Not connected')
        self.transfers.log('FAILED: ' + msg)
        self.toast('Could not connect', msg, 'error')

    def _connected(self, start, entries):
        s = self.conn
        sess = self.sess
        sess.connecting = False
        self.connected = True
        self.card.connect_btn.configure(state='normal', text='Connect')
        self.hide_card()
        self.remote_empty.place_forget()
        self._set_status('ok', f'Connected · {s.host}')
        self.transfers.log(f'Connected. Server starts in {start}')
        if self.v_save_profile.get():
            self._save_profile_now(s)
        sess.set_title(self.v_profile_name.get().strip() or s.host)
        self._make_edit_manager(sess)
        self.toast('Connected', f'{s.protocol} · {s.host}:{s.port}', 'success')
        self._show_remote(start, entries)

    def disconnect(self):
        sess = self.sess
        r, self.browser = self.browser, None
        self.connected = False
        sess.connecting = False
        if r:
            def bye():
                r.close()
                core.POOL.drop(r.s)
            threading.Thread(target=bye, daemon=True).start()
        self._set_status('off', 'Not connected')
        self.remote.tree.delete(*self.remote.tree.get_children())
        self.remote.sub_lbl.configure(text='not connected')
        self.remote.set_path('', [])
        self.remote.count_lbl.configure(text='')
        self.remote_empty.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.remote_empty.lift()
        self.transfers.log('Disconnected.')

    # -- local pane --------------------------------------------------------------------------
    def local_rows(self, path: str) -> List[dict]:
        rows = []
        self.local_status = {}
        if path == '':
            for c in string.ascii_uppercase:
                d = f'{c}:\\'
                if os.path.exists(d):
                    rows.append(dict(iid=d, name=d, icon='drive', is_dir=True, size='', mtime=''))
            return rows
        rows.append(dict(iid='..', name='.. (up)', icon='up', is_dir=True, size='', mtime=''))
        dirs, files = [], []
        try:
            with os.scandir(path) as it:
                for e in it:
                    try:
                        st = e.stat()
                        if e.is_dir():
                            dirs.append((e.name, e.path, st))
                        else:
                            files.append((e.name, e.path, st))
                    except OSError:
                        continue
        except OSError as ex:
            self.toast('Cannot open folder', str(ex), 'error')
        check = self.v_check_mod.get()
        for name, full, st in sorted(dirs, key=lambda x: x[0].lower()):
            icon = 'folder'
            if check:
                c = core.check_mod_folder(full)
                self.local_status[full] = c
                if c['status'] == 'ok':
                    icon = 'folder_ok'
                elif c['status'] == 'nested':
                    icon = 'folder_warn'
            rows.append(dict(iid=full, name=name, icon=icon, is_dir=True, size='', mtime=core.fmt_time(int(st.st_mtime))))
        for name, full, st in sorted(files, key=lambda x: x[0].lower()):
            rows.append(dict(iid=full, name=name, icon=th.kind_for(name), is_dir=False, size=core.human_size(st.st_size),
                             mtime=core.fmt_time(int(st.st_mtime))))
        return rows

    def local_crumbs(self, path: str) -> List[Tuple[str, str]]:
        crumbs = [('This PC', '')] if sys.platform == 'win32' else []
        if path == '':
            return crumbs or [('/', '/')]
        p = Path(path)
        acc = None
        for part in p.parts:
            acc = Path(part) if acc is None else acc / part
            crumbs.append((part.rstrip('\\/') + ('\\' if part.endswith(('\\', '/')) and len(part) == 3 else '') or '/',
                           str(acc)))
        return crumbs

    def local_go(self, path: str):
        path = os.path.expanduser(path.strip().strip('"')) if path else ''
        if path and not os.path.isdir(path):
            self.toast('Folder not found', path, 'error')
            return
        self.local_path = os.path.abspath(path) if path else ''
        rows = self.local_rows(self.local_path)
        self.local.set_path(self.local_path or 'This PC', self.local_crumbs(self.local_path))
        self.local.populate(rows, 'This folder is empty')
        n = len([r for r in rows if r['iid'] != '..'])
        self.local.sub_lbl.configure(text=f'{n} items')
        self.on_local_selection()

    def local_refresh(self):
        self.local_go(self.local_path)

    def local_home(self):
        d = Path.home() / 'Downloads'
        self.local_go(str(d if d.is_dir() else Path.home()))

    def local_up(self):
        if self.local_path == '':
            return
        parent = os.path.dirname(self.local_path.rstrip('\\/')) if self.local_path.rstrip('\\/') else ''
        if not parent or parent == self.local_path:
            self.local_go('' if sys.platform == 'win32' else self.local_path)
        else:
            self.local_go(parent)

    def local_open(self, iid: str):
        if iid == '..':
            self.local_up()
        elif os.path.isdir(iid):
            self.local_go(iid)

    def local_newfolder(self):
        name = self.prompt('New folder', f'Create a folder inside {self.local_path}:', '', 'Create')
        if name and name.strip():
            try:
                os.makedirs(os.path.join(self.local_path, name.strip()), exist_ok=False)
                self.local_refresh()
            except OSError as e:
                self.toast('Could not create folder', str(e), 'error')

    def local_selected_paths(self) -> List[str]:
        return [p for p in self.local.selected() if os.path.exists(p)]

    def on_local_selection(self):
        for w in self.badges.winfo_children():
            w.destroy()
        sel = self.local_selected_paths()
        self.local.count_lbl.configure(text=f'{len(sel)} selected' if sel else '')
        if not self.v_check_mod.get():
            return
        ok_bg, ok_fg = ('#dcfce7', '#16300a'), th.OK
        warn_bg, warn_fg = ('#ffedd5', '#3a1d08'), th.RUST

        def pill(text, bg, fg):
            ctk.CTkLabel(self.badges, text=text, font=self.f_small, text_color=fg, fg_color=bg, corner_radius=10,
                         height=22, padx=10).pack(side='left', padx=3)
        if sel:
            dirs = [p for p in sel if os.path.isdir(p)]
            for p in dirs[:2]:
                c = self.local_status.get(p) or core.check_mod_folder(p)
                nm = elide(os.path.basename(p), 18)
                if c['status'] == 'ok':
                    pill(f'✔  {nm}', ok_bg, ok_fg)
                elif c['status'] == 'nested':
                    pill(f'!  {nm} · too deep', warn_bg, warn_fg)
                else:
                    pill(f'!  {nm} · no ModInfo', warn_bg, warn_fg)
            if len(dirs) > 2:
                pill(f'+{len(dirs) - 2}', ('#e2e8e3', '#232a25'), th.MUTED)
        else:
            ok = sum(1 for c in self.local_status.values() if c['status'] == 'ok')
            bad = sum(1 for c in self.local_status.values() if c['status'] == 'nested')
            if ok:
                pill(f"✔  {ok} mod folder{'s' if ok != 1 else ''} here", ok_bg, ok_fg)
            if bad:
                pill(f'!  {bad} nested too deep', warn_bg, warn_fg)

    # -- remote pane -------------------------------------------------------------------------
    def _need_connection(self) -> bool:
        if not self.connected:
            self.toast('Not connected', 'Connect to your server first.', 'info')
            self.show_card()
            return False
        return True

    def _browser_op(self, fn, on_ok=None, what='Server action'):
        def work():
            with self.browse_lock:
                try:
                    r = self.browser
                    if r is None:
                        return
                    try:
                        if not r.connected:
                            r.connect()
                        result = fn(r)
                    except (OSError, EOFError, ftplib.error_temp, ftplib.error_reply) as e:
                        if not core.is_retryable(e, True):
                            raise
                        r.close()
                        self.post(lambda: self.transfers.log('Connection dropped - reconnecting …'))
                        r.connect()
                        result = fn(r)
                    if on_ok:
                        self.post(lambda: on_ok(result))
                except Exception as e:
                    msg = core.friendly_error(e, self.conn.host, self.conn.port, self.conn.protocol)
                    self.post(lambda: self._op_failed(what, msg))
        self.spawn(work).start()

    def _op_failed(self, what, msg):
        self.transfers.log(f'{what} failed: {msg}')
        self.toast(f'{what} failed', msg, 'error')

    def remote_go(self, path: str):
        if not self._need_connection():
            return
        path = core.norm_remote(path)
        self._browser_op(lambda r: (path, r.listdir(path)), lambda res: self._show_remote(*res), what=f'Open {path}')

    def remote_refresh(self):
        if self.connected:
            self.remote_go(self.remote_path)

    def remote_up(self):
        if self.connected and self.remote_path != '/':
            self.remote_go(posixpath.dirname(self.remote_path))

    def remote_open(self, iid: str):
        if iid == '..':
            self.remote_up()
        elif iid in self.remote_entries:
            if self.remote_entries[iid].is_dir:
                self.remote_go(core.rjoin(self.remote_path, iid))
            else:
                self.edit_selected(iid)

    def _show_remote(self, path, entries):
        self.remote_path = path
        self.remote_entries = {e.name: e for e in entries}
        rows = []
        if path != '/':
            rows.append(dict(iid='..', name='.. (up)', icon='up', is_dir=True, size='', mtime=''))
        for e in sorted(entries, key=lambda x: (not x.is_dir, x.name.lower())):
            rows.append(dict(iid=e.name, name=e.name, icon='folder' if e.is_dir else th.kind_for(e.name),
                             is_dir=e.is_dir, size='' if e.is_dir else core.human_size(e.size),
                             mtime=core.fmt_time(e.mtime)))
        crumbs = [('/', '/')]
        acc = ''
        for part in [p for p in path.split('/') if p]:
            acc += '/' + part
            crumbs.append((part, acc))
        self.remote.set_path(path, crumbs)
        self.remote.populate(rows, 'This server folder is empty')
        self.remote.sub_lbl.configure(text=f'{self.conn.host}' if self.conn else '')
        self.remote.count_lbl.configure(text=f'{len(entries)} items')
        self.up_btn.configure(text='Upload')
        name = self.v_profile.get()
        if name in self.store.data['profiles']:
            try:
                self.store.set_last_folder(name, path)
            except OSError:
                pass

    def selected_remote(self) -> List[core.RemoteEntry]:
        return [self.remote_entries[i] for i in self.remote.tree.selection() if i in self.remote_entries]

    def on_remote_selection(self):
        n = len(self.remote.selected())
        self.remote.count_lbl.configure(text=f'{n} selected' if n else f'{len(self.remote_entries)} items')

    def remote_newfolder(self):
        if not self._need_connection():
            return
        name = self.prompt('New folder', f'Create a folder inside {self.remote_path}:', '', 'Create')
        if not name or not name.strip():
            return
        target = core.rjoin(self.remote_path, name.strip())
        self._browser_op(lambda r: (r.mkdir(target), r.listdir(self.remote_path))[1],
                         lambda ents: (self.transfers.log(f'Created folder {target}'),
                                       self._show_remote(self.remote_path, ents)), what='Create folder')

    def rename_selected(self):
        if self.active_pane != 'remote':
            sel = self.local_selected_paths()
            if len(sel) == 1:
                self.local_rename(sel[0])
            return
        sel = self.selected_remote()
        if len(sel) != 1:
            self.toast('Rename', 'Select exactly one server item.', 'info')
            return
        new = self.prompt('Rename', f'New name for “{sel[0].name}”:', sel[0].name, 'Rename')
        if not new or new.strip() == sel[0].name:
            return
        old_p, new_p = core.rjoin(self.remote_path, sel[0].name), core.rjoin(self.remote_path, new.strip())
        self._browser_op(lambda r: (r.rename(old_p, new_p), r.listdir(self.remote_path))[1],
                         lambda ents: (self.transfers.log(f'Renamed {old_p} → {new_p}'),
                                       self._show_remote(self.remote_path, ents)), what='Rename')

    def delete_selected(self):
        sel = self.selected_remote()
        if not sel or not self._need_connection():
            return
        names = [('[folder] ' if e.is_dir else '') + e.name for e in sel]
        ans = self.choose('Delete from the server?',
                          f'These will be permanently removed from {self.remote_path}. Folders are deleted with '
                          f'everything inside. This cannot be undone. (Files on your PC are never touched.)',
                          [('Cancel', False, 'plain'),
                           (f"Delete {len(sel)} item{'s' if len(sel) != 1 else ''}", True, 'danger')],
                          details=names[:30], icon='danger')
        if not ans:
            return
        self.start_delete([(core.rjoin(self.remote_path, e.name), e.is_dir) for e in sel], self.remote_path)

    def start_delete(self, items: List[Tuple[str, bool]], where: str):
        """Delete on the server as a job in the Transfers panel: progress bar, Cancel, several
        connections at once (like uploads), and browsing stays free while it runs."""
        if self._queue_job(f'Delete of {len(items)} item(s) in {where}', lambda: self.start_delete(items, where)):
            return
        if not self._begin_job(f'Deleting from {where}'):
            return
        s = self.conn
        rep = UiReporter(self)
        cancel = self.cancel_event
        w = int(self.v_workers.get())
        self.transfers.log(f'Deleting {len(items)} item(s) from {where} with up to {w} connection(s) …')

        def work():
            try:
                res = core.delete_many(lambda: core.PooledRemote(s), items, rep, cancel, workers=w,
                                       host_desc=(s.host, s.port, s.protocol))
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: self._end_job('Delete failed: ' + msg, False, 'Delete failed', msg))
                return
            ok = not res.failed and not res.cancelled
            if res.failed:
                self.post(lambda: self.transfers.show_failures(res.failed))
            self.post(lambda: self._end_job(res.summary(), ok, 'Deleted' if ok else 'Delete finished with problems',
                                            res.summary() + (f' - first: {res.failed[0][0]}: {res.failed[0][1]}'
                                                             if res.failed else '')))
        self.spawn(work).start()

    # -- jobs --------------------------------------------------------------------------------
    def on_sync_toggle(self):
        if not self.v_sync.get():
            self.v_delete.set(False)

    def on_delete_toggle(self):
        if self.v_delete.get():
            if not self.v_sync.get():
                self.v_sync.set(True)
            self.toast('Delete extras is on', 'After a sync you will see exactly what would be removed and must confirm.',
                       'warn')

    def _busy(self) -> bool:
        return bool(self.transfers.active)

    def _begin_job(self, title) -> bool:
        if self._busy():
            self.toast('Busy', 'A transfer is already running.', 'info')
            return False
        self.cancel_event.clear()
        self.transfers.begin(title)
        return True

    def _queue_job(self, what: str, fn: Callable) -> bool:
        """Upload / Download stay clickable during a transfer: the new job waits its turn."""
        if not self._busy():
            return False
        self.job_queue.append(fn)
        n = len(self.job_queue)
        self.toast('Queued', f'{what} will start when the current transfer finishes ({n} waiting).', 'info')
        self.transfers.log(f'Queued: {what} ({n} waiting)')
        return True

    def _run_next_job(self):
        if self._busy() or not self.job_queue:
            return
        fn = self.job_queue.pop(0)
        try:
            fn()
        except Exception:
            traceback.print_exc()

    def cancel_job(self):
        self.cancel_event.set()
        self.job_queue.clear()
        d = getattr(self, '_conflict_dlg', None)
        if d is not None:
            try:
                d.result = ('cancel', False)
                d.destroy()
            except Exception:
                pass
        self.transfers.log('Cancel requested - disconnecting and stopping …')
        self.transfers.stats.configure(text='Cancelling …', text_color=th.TEXT)
        self.transfers.cancel_btn.configure(state='disabled', border_color=th.BORDER, text_color=th.MUTED)

    def _end_job(self, summary: str, ok: bool, toast_title: str, toast_msg: str = ''):
        self.transfers.end(summary, ok)
        self.transfers.log(summary)
        self.toast(toast_title, toast_msg or summary, 'success' if ok else 'error')
        self.remote_refresh()
        if self.job_queue:
            sess = self.sess
            self.after(400, lambda: self._in(sess, self._run_next_job))

    def _in(self, sess, fn):
        if sess in self.sessions:
            with self.using(sess):
                fn()

    # -- resumable job journal -------------------------------------------------------------
    def _job_start(self, kind: str, items: list, dest: str):
        sess = self.sess
        sess.job_id = None
        s = self.conn
        if not s:
            return
        site = {'name': self.v_profile.get(), 'protocol': s.protocol, 'host': s.host, 'port': s.port,
                'username': s.username}
        try:
            sess.job_id = self.job_store.add(kind, site, items, dest)
        except Exception:
            traceback.print_exc()

    def _job_finish(self, res=None):
        """Finished and cancelled jobs leave the file; one that stopped early (connection never came
        back) stays so it can be resumed."""
        sess = self.sess
        jid = sess.job_id
        if not jid:
            return
        keep = res is None or bool(res.failed) and bool(getattr(res, 'stopped_early', '')) and not res.cancelled
        if keep:
            self.job_store.mark(jid, 'interrupted')
        else:
            self.job_store.remove(jid)
            sess.job_id = None

    def _offer_resume(self):
        pend = self.job_store.pending()
        if not pend:
            return
        n = len(pend)
        first = self.job_store.describe(pend[0])
        text = (f"{n} unfinished transfer{'s' if n != 1 else ''} from last time ({first}{' …' if n > 1 else ''}). "
                f'Continue where they stopped?')
        t = self.cur.transfers
        t.show_resume(text, self.resume_jobs, self.dismiss_jobs)
        if not t.expanded:
            t.toggle()
        t.show_transfers()
        self.toast('Unfinished transfers',
                   f"{n} transfer{'s were' if n != 1 else ' was'} interrupted. Press Resume in the Transfers panel.",
                   'info')

    def dismiss_jobs(self):
        for t in self.sessions:
            t.transfers.hide_resume()
        for j in self.job_store.pending():
            self.job_store.remove(j['id'])

    def resume_jobs(self):
        jobs = self.job_store.pending()
        for t in self.sessions:
            t.transfers.hide_resume()
        if not jobs:
            return
        sess = self.sess
        for j in jobs:
            sess.job_queue.append(lambda j=j: self._run_saved_job(j))
        self._run_next_job()

    def _conn_for_job(self, job) -> Optional[core.ConnectionSettings]:
        site = job.get('site', {})
        key = (site.get('host'), int(site.get('port') or 0), site.get('username'))
        for t in self.sessions:
            c = t.conn
            if c and (c.host, int(c.port), c.username) == key:
                return c
        names = [site.get('name')] + self.store.names()
        for name in names:
            prof = self.store.get(name) if name else None
            if not prof:
                continue
            if not (prof.get('host'), int(prof.get('port') or 0), prof.get('username')) == key:
                continue
            pw = self._site_password(name)
            if pw is None:
                continue
            if not pw and self.store.has_password(name):
                continue
            if not pw and not prof.get('key_file'):
                continue
            return core.ConnectionSettings(prof.get('protocol', 'SFTP'), key[0], key[1], key[2], pw or '',
                                           key_file=prof.get('key_file', ''))
        return None

    def _run_saved_job(self, job):
        conn = self._conn_for_job(job)
        desc = self.job_store.describe(job)
        if conn is None:
            self.transfers.log(f'Cannot resume the {desc}: no saved password for {site_label(job)}. Connect to it '
                               f'once (it stays in the list), then press Resume again.')
            self.toast('Cannot resume yet', f'Connect to {site_label(job)} first, then resume.', 'info')
            self.transfers.show_resume(f'{desc}: connect to that server first.', self.resume_jobs, self.dismiss_jobs)
            self.job_queue.clear()
            return
        title = f'Resuming {desc}'
        if not self._begin_job(title):
            return
        sess = self.sess
        sess.job_id = job['id']
        rep = UiReporter(self)
        cancel = self.cancel_event
        w, junk = int(self.v_workers.get()), bool(self.v_junk.get())
        safe = self._safe_overwrite()
        kind = 'Upload' if job['kind'] == 'upload' else 'Download'
        dest = job['dest']

        def work():
            try:
                res = mt.run_job(job, lambda: core.PooledRemote(conn), rep, cancel, workers=w, skip_junk=junk,
                                 host_desc=(conn.host, conn.port, conn.protocol), retries=6, safe_overwrite=safe)
                self.post(lambda: (self._finish_batch(kind, res, None, dest), self.local_refresh()))
            except Exception as e:
                msg = core.friendly_error(e, conn.host, conn.port, conn.protocol)
                self.post(lambda: (self._job_finish(None),
                                   self._end_job(f'{kind} failed: ' + msg, False, f'{kind} failed', msg)))
        self.transfers.log(title)
        self.job = self.spawn(work)
        self.job.start()

    # -- conflicts ---------------------------------------------------------------------------
    def ask_conflict(self, c):
        """(action, apply_to_all) for a file that already exists. Tests replace this."""
        return conflict_dialog(self, c)

    def _conflict_callback(self, cancel):
        sess = self.sess

        def cb(c):
            answer = queue.Queue()
            self.post(lambda: answer.put(self.ask_conflict(c)), sess)
            while True:
                try:
                    return answer.get(timeout=0.2)
                except queue.Empty:
                    if cancel.is_set():
                        return ('cancel', False)
        return cb

    def _safe_overwrite(self) -> bool:
        return bool(self.settings.get('safe_overwrite', False))

    def _engine_opts(self, cancel) -> dict:
        return dict(workers=int(self.v_workers.get()), skip_junk=bool(self.v_junk.get()), retries=6,
                    conflict_mode=CONFLICT_LABELS.get(self.v_conflict.get(), 'ask'),
                    on_conflict=self._conflict_callback(cancel))

    # -- upload ------------------------------------------------------------------------------
    def upload_selected(self):
        paths = self.local_selected_paths()
        if not paths:
            self.toast('Nothing selected', 'Select files or folders in the left pane first.', 'info')
            return
        self.start_upload(paths, self.remote_path)

    def _confirm_mod_folders(self, paths: List[str]) -> Optional[List[str]]:
        if not self.v_check_mod.get():
            return paths
        out = []
        missing = []
        for p in paths:
            c = core.check_mod_folder(p)
            name = os.path.basename(p)
            if c['status'] == 'ok':
                out.append(p)
            elif c['status'] == 'nested':
                inner = ', '.join(os.path.basename(i) for i in c['inner'])
                ans = self.choose('ModInfo.xml is one level too deep',
                                  f'“{name}” has no ModInfo.xml directly inside it - it is one folder deeper, in: '
                                  f'{inner}.\n\n7 Days to Die only loads a mod when its folder directly contains '
                                  f'ModInfo.xml, so uploading this as-is will usually not work.',
                                  [('Cancel', None, 'plain'), ('Upload as is', 'as_is', 'plain'),
                                   ('Upload inner folder(s)', 'inner', 'accent')], icon='warn', width=520)
                if ans is None:
                    return None
                out.extend(c['inner'] if ans == 'inner' else [p])
            elif c['status'] == 'missing':
                missing.append(p)
                out.append(p)
            else:
                if c.get('archive'):
                    ans = self.choose('Archive file',
                                      f'“{name}” is a compressed archive. The server cannot load mods from '
                                      f'.zip/.rar/.7z files - extract it on your PC first.',
                                      [('Cancel', None, 'plain'), ('Upload anyway', True, 'accent')], icon='warn')
                    if not ans:
                        return None
                out.append(p)
        if missing:
            names = [os.path.basename(m) for m in missing]
            ans = self.choose('No ModInfo.xml found',
                              f'No ModInfo.xml was found in “{names[0]}” (or one folder below it). A 7 Days to Die '
                              f'mod folder needs one.' if len(names) == 1 else
                              f'{len(names)} of the folders you picked have no ModInfo.xml (or one folder below). '
                              f'Fine if these are not mods (config, saves, maps ...).',
                              [('Cancel', None, 'plain'), ('Upload anyway', True, 'accent')], icon='warn',
                              details=names[:40] if len(names) > 1 else None)
            if not ans:
                return None
        return out

    def start_upload(self, paths: List[str], dest: str):
        if not self._need_connection():
            return
        if self._queue_job(f'Upload of {len(paths)} item(s) to {dest}', lambda: self.start_upload(paths, dest)):
            return
        paths = self._confirm_mod_folders(list(paths))
        if not paths:
            return
        s = self.conn
        sync, delete_extra = self.v_sync.get(), self.v_delete.get()
        if not self._begin_job(f'Uploading to {dest}'):
            return
        rep = UiReporter(self)
        cancel = self.cancel_event
        opts = self._engine_opts(cancel)
        sess = self.sess
        safe = self._safe_overwrite()
        self._job_start('upload', list(paths), dest)

        def confirm_delete(items):
            answer = queue.Queue()

            def ask():
                files = [p for p, d in items if not d]
                dirs = [p for p, d in items if d]
                answer.put(bool(self.choose('Delete files from the server?',
                                            f'{len(files)} file(s) and {len(dirs)} folder(s) on the server are no '
                                            f'longer on your PC. Delete them from the server? This cannot be undone.',
                                            [('Keep them', False, 'plain'), ('Delete from server', True, 'danger')],
                                            details=[p for p, _ in items][:60], icon='danger', width=560)))
            self.post(ask, sess)
            while True:
                try:
                    return answer.get(timeout=0.2)
                except queue.Empty:
                    if cancel.is_set():
                        return False

        def work():
            try:
                up = core.Uploader(lambda: core.PooledRemote(s), rep, cancel, sync=sync, delete_extra=delete_extra,
                                   confirm_delete=confirm_delete, host_desc=(s.host, s.port, s.protocol),
                                   safe_overwrite=safe, **opts)
                res = up.run(paths, dest)
                self.post(lambda: self._finish_batch('Upload', res, up, dest))
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: (self._job_finish(None),
                                   self._end_job('Upload failed: ' + msg, False, 'Upload failed', msg)))
        self.transfers.log(f"Upload to {dest} ({'sync' if sync else 'normal'} mode): {len(paths)} item(s)")
        self.job = self.spawn(work)
        self.job.start()

    def _finish_batch(self, kind: str, res, runner, dest: str):
        """End of an upload/download batch: summary, the failures (if any) and a Retry button."""
        self._job_finish(res)
        ok = not res.failed and not res.cancelled
        title = f'{kind} complete' if ok else f'{kind} cancelled' if res.cancelled else f'{kind} finished with errors'
        detail = res.summary()
        if res.failed:
            detail = f'{res.summary()}. First problem: {res.failed[0][0]} - {res.failed[0][1]}'
        self._end_job(res.summary(), ok, title, detail)
        if res.failed:
            self.transfers.log(f'--- {len(res.failed)} file(s) FAILED ---')
            for name, msg in res.failed:
                self.transfers.log(f'FAILED {name}: {msg}')
            self.transfers.show_failures(res.failed)
            if res.stopped_early:
                self.transfers.log(res.stopped_early)
            if res.failed_tasks and runner is not None:
                self.transfers.show_retry(len(res.failed_tasks),
                                          lambda: self._retry_failed(kind, res, runner, dest))

    def _retry_failed(self, kind: str, res, runner, dest: str):
        if runner is None:
            return
        if not self._need_connection() or not self._begin_job(f'Retrying {len(res.failed_tasks)} failed file(s)'):
            self.transfers.show_retry(len(res.failed_tasks), lambda: self._retry_failed(kind, res, runner, dest))
            return
        s = self.conn
        runner.cancel = self.cancel_event

        def work():
            try:
                res2 = runner.retry_failed(res, dest) if kind == 'Upload' else runner.retry_failed(res)
                self.post(lambda: self._finish_batch(kind, res2, runner, dest))
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: self._end_job(f'{kind} retry failed: ' + msg, False, f'{kind} failed', msg))
        self.transfers.log(f'Retrying {len(res.failed_tasks)} failed file(s) ...')
        self.job = self.spawn(work)
        self.job.start()

    # -- download ----------------------------------------------------------------------------
    def download_selected(self):
        sel = self.selected_remote()
        if not sel:
            self.toast('Nothing selected', 'Select files or folders in the Server pane first.', 'info')
            return
        self.start_download(self._remote_items([e.name for e in sel]), self.local_path)

    def _remote_items(self, names: List[str]) -> List[tuple]:
        """(full remote path, is_dir from the listing, size, mtime) for names in the current server folder.
        The mtime lets a half-fetched '.part' file be continued after a drop."""
        out = []
        for n in names:
            e = self.remote_entries.get(n)
            out.append((core.rjoin(self.remote_path, n), e.is_dir if e else None, e.size if e else 0,
                        e.mtime if e else None))
        return out

    def start_download(self, items, dest: str):
        """items: list of (remote_path, is_dir_or_None, size) - or plain remote paths."""
        if not self._need_connection():
            return
        if not dest or not os.path.isdir(dest):
            self.toast('Pick a PC folder first', 'Open the folder you want in the left pane.', 'info')
            return
        items = [(i, None, 0) if isinstance(i, str) else tuple(i) for i in items]
        items = [i if len(i) < 4 or i[3] is None else (i[0], i[1], i[2], i[3]) for i in items]
        if self._queue_job(f'Download of {len(items)} item(s) to {dest}', lambda: self.start_download(items, dest)):
            return
        if not self._begin_job(f'Downloading to {dest}'):
            return
        rep = UiReporter(self)
        cancel = self.cancel_event
        s = self.conn
        opts = self._engine_opts(cancel)
        self._job_start('download', [list(i) for i in items], dest)

        def work():
            try:
                dl = core.Downloader(lambda: core.PooledRemote(s), rep, cancel, host_desc=(s.host, s.port, s.protocol),
                                     **opts)
                res = dl.run(items, dest)
                self.post(lambda: (self._finish_batch('Download', res, dl, dest), self.local_refresh()))
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: (self._job_finish(None),
                                   self._end_job('Download failed: ' + msg, False, 'Download failed', msg)))
        self.transfers.log(f'Download to {dest}: {len(items)} item(s)')
        self.job = self.spawn(work)
        self.job.start()

    # -- edit in place -----------------------------------------------------------------------
    def opener(self, path: str):
        """Open a downloaded server file for editing (see Settings > Edit in place)."""
        mode = self.settings.get('editor') or 'ask'
        mt.default_opener(path, '' if mode in ('ask', 'best') else mode)

    # -- which program edits a file ------------------------------------------------------------
    def choose_program(self, name: str, force_ask: bool = False) -> Optional[str]:
        """The program to open `name` with: asked in a pop-up (Settings > Edit in place: "Ask
        every time", the default), unless a program was remembered for this file type or a fixed
        one is set. Returns a command for mt.launch, 'best' (old automatic choice), or None when
        the pop-up was closed."""
        ext = os.path.splitext(name)[1].lower()
        mode = self.settings.get('editor') or 'ask'
        by_ext = self.settings.setdefault('editor_by_ext', {})
        if not force_ask:
            if mode == 'ask':
                cmd = by_ext.get(ext)
                if cmd and mt.program_ok(cmd):
                    return cmd
            elif mode == 'best' or mt.program_ok(mode):
                return mode
        res = open_with(self, os.path.basename(name), mt.installed_programs(), remember_ext=ext,
                        current=self.settings.get('last_editor', ''))
        if not res:
            return None
        cmd, remember = res
        self.settings['last_editor'] = cmd
        if remember and ext:
            by_ext[ext] = cmd
        self._save_settings()
        return cmd

    def opener_for(self, cmd: str, name: str) -> Callable[[str], None]:
        if cmd == 'best':
            return lambda p: mt.default_opener(p, '')
        ext = os.path.splitext(name)[1].lower()

        def run(p):
            try:
                mt.launch(cmd, p)
            except OSError:
                # don't keep sending this file type to a program that won't start: ask next time
                self.post(lambda: self._forget_program(ext, cmd), None)
                raise
        return run

    def _forget_program(self, ext: str, cmd: str):
        by_ext = self.settings.get('editor_by_ext', {})
        if by_ext.get(ext) == cmd:
            del by_ext[ext]
        if self.settings.get('last_editor') == cmd:
            self.settings['last_editor'] = ''
        self._save_settings()

    def _make_edit_manager(self, sess: 'Session'):
        c = sess.conn
        key = (c.protocol, c.host, c.port, c.username)
        if sess.edit is not None:
            if getattr(sess, 'edit_key', None) == key:
                return
            sess.edit.stop_all()

        def notify(ev, es, text):
            self.post(lambda: self._edit_event(ev, es, text), sess)
        sess.edit_key = key
        sess.edit = mt.EditManager(lambda c=c: core.PooledRemote(c), opener=lambda path: self.opener(path),
                                   notify=notify, site=f'{c.host}:{c.port}:{c.username}')

    def edit_selected(self, name: Optional[str] = None, force_ask: bool = False):
        if not self._need_connection():
            return
        if name:
            names = [name]
        else:
            names = [e.name for e in self.selected_remote() if not e.is_dir]
        if not names:
            self.toast('Edit in place', 'Select a file on the server first.', 'info')
            return
        cmd = self.choose_program(names[0], force_ask)
        if cmd is None:
            return
        opener = self.opener_for(cmd, names[0])
        for n in names:
            self.edit_remote_path(core.rjoin(self.remote_path, n), opener=opener)

    def edit_remote_path(self, path: str, sess: Optional['Session'] = None, opener=None):
        sess = sess or self.sess
        if sess.edit is None:
            self.toast('Not connected', 'Connect first.', 'info')
            return
        mgr = sess.edit
        self.post(lambda: sess.transfers.log(f'Opening {path} for editing …'), sess)

        def work():
            try:
                mgr.start(path, opener=opener)
            except Exception as e:
                c = sess.conn
                msg = core.friendly_error(e, c.host, c.port, c.protocol) if c else str(e)
                self.post(lambda: (sess.transfers.log(f'Could not open {path}: {msg}'),
                                   self.toast('Could not open the file', msg, 'error')), sess)
        t = threading.Thread(target=lambda: (setattr(self._tl, 'sess', sess), work()), daemon=True)
        t.start()

    def _edit_event(self, ev, es, text):
        name = posixpath.basename(es.remote)
        sess = self.sess
        if ev == 'opened':
            self.toast(f'Editing {name}', 'Opened in your editor. Every save is uploaded back automatically.', 'info')
            sess.transfers.log(f'Editing {es.remote} (temp copy {es.local})')
        elif ev == 'uploading':
            sess.transfers.log(f'Saved {name} - uploading …')
        elif ev == 'uploaded':
            self.toast('Saved to the server', f'{name} was uploaded.', 'success')
            sess.transfers.log(f'Uploaded {es.remote} after you saved it')
        elif ev == 'error':
            if text and text.startswith('Could not open'):
                self.toast(f'Could not open {name}', text, 'error')
                sess.transfers.log(f'{text} ({es.remote})')
            else:
                self.toast(f'Could not upload {name}', text or es.error, 'error')
                sess.transfers.log(f'Edit upload FAILED for {es.remote}: {text or es.error}')
        elif ev == 'closed':
            sess.transfers.log(f'Stopped watching {es.remote}')
        self._update_edit_indicator()

    def _update_edit_indicator(self):
        n = sum(t.edit.count for t in self.sessions if t.edit)
        shown = bool(self.edit_pill.winfo_manager())
        if n:
            self.edit_pill.configure(text=f"Editing {n} file{'s' if n != 1 else ''}")
            if not shown:
                self.edit_pill.pack(side='right', padx=(0, 10), after=self.backups_btn)
        elif shown:
            self.edit_pill.pack_forget()

    def open_editing(self):
        EditingDialog(self).run()

    def preview_selected(self):
        if not self._need_connection():
            return
        sel = [e for e in self.selected_remote() if not e.is_dir]
        if not sel:
            self.toast('Preview', 'Select a file on the server first.', 'info')
            return
        e = sel[0]
        return PreviewWindow(self, self.sess, core.rjoin(self.remote_path, e.name), e.size, e.mtime)

    # -- sync --------------------------------------------------------------------------------
    def open_sync(self):
        if not self._need_connection():
            return
        return SyncDialog(self)

    def run_sync_items(self, todo, local: str, remote: str):
        if not self._begin_job(f"Syncing {os.path.basename(local.rstrip('/\\')) or local}"):
            return False
        s = self.conn
        rep = UiReporter(self)
        cancel = self.cancel_event
        w = int(self.v_workers.get())
        safe = self._safe_overwrite()
        self.transfers.log(f'Sync: {local} ↔ {remote} ({sum(1 for i in todo if i.checked)} change(s))')

        def work():
            try:
                res = sy.apply(todo, local, remote, lambda: core.PooledRemote(s), rep, cancel, workers=w,
                               host_desc=(s.host, s.port, s.protocol), retries=6, safe_overwrite=safe)
                self.post(lambda: self._finish_sync(res))
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: self._end_job('Sync failed: ' + msg, False, 'Sync failed', msg))
        self.job = self.spawn(work)
        self.job.start()
        return True

    def _finish_sync(self, res):
        ok = not res.failed and not res.cancelled
        title = 'Sync complete' if ok else 'Sync cancelled' if res.cancelled else 'Sync finished with errors'
        detail = res.text() + (f'. First problem: {res.failed[0][0]} - {res.failed[0][1]}' if res.failed else '')
        self._end_job(res.text(), ok, title, detail)
        if res.failed:
            self.transfers.log(f'--- {len(res.failed)} item(s) FAILED ---')
            for name, msg in res.failed:
                self.transfers.log(f'FAILED {name}: {msg}')
            self.transfers.show_failures(res.failed)
        self.local_refresh()

    # -- server to server --------------------------------------------------------------------
    def copy_between_tabs(self, items, src: 'Session', dst: 'Session'):
        """Drag from one server tab onto another: fetch to a temp folder, then send it to the other
        server's current folder."""
        import shutil
        import tempfile
        if not dst.connected:
            self.toast('Not connected', 'That tab is not connected to a server.', 'info')
            return
        with self.using(src):
            if not self._begin_job(f'Copying to {dst.title}'):
                return
            rep = UiReporter(self, src)
            cancel = src.cancel_event
            opts = self._engine_opts(cancel)
            safe = self._safe_overwrite()
            s, d = src.conn, dst.conn
            dest_dir = dst.remote_path
            src.job_id = None
        tmp = tempfile.mkdtemp(prefix='maddrop_xfer_')

        def work():
            try:
                dl = core.Downloader(lambda: core.PooledRemote(s), rep, cancel, host_desc=(s.host, s.port, s.protocol),
                                     **opts)
                r1 = dl.run(items, tmp)
                if r1.failed or r1.cancelled:
                    self.post(lambda: self._finish_batch('Download', r1, dl, tmp), src)
                    return
                up = core.Uploader(lambda: core.PooledRemote(d), rep, cancel, host_desc=(d.host, d.port, d.protocol),
                                   safe_overwrite=safe, **opts)
                r2 = up.run([os.path.join(tmp, n) for n in sorted(os.listdir(tmp))], dest_dir)

                def fin():
                    self._finish_batch('Upload', r2, up, dest_dir)
                    if dst.connected:
                        with self.using(dst):
                            self.remote_refresh()
                self.post(fin, src)
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                self.post(lambda: self._end_job('Copy failed: ' + msg, False, 'Copy failed', msg), src)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        src.job = threading.Thread(target=lambda: (setattr(self._tl, 'sess', src), work()), daemon=True)
        src.job.start()

    # -- drag and drop -----------------------------------------------------------------------
    def _pane_of(self, widget) -> Optional[Pane]:
        while widget is not None:
            if widget is self.local:
                return self.local
            if widget is self.remote:
                return self.remote
            widget = getattr(widget, 'master', None)
        return None

    def _tab_of(self, widget):
        while widget is not None:
            for sess in self.sessions:
                if widget is sess.tab:
                    return sess
            widget = getattr(widget, 'master', None)
        return None

    def _setup_drag(self):
        for pane in self.panes:
            self._drag_bind(pane)
        self.bind_all('<Escape>', self._drag_cancel, add='+')

    def _drag_bind(self, pane):
        t = pane.tree
        t.bind('<ButtonPress-1>', lambda e, p=pane: self._drag_press(e, p), add='+')
        t.bind('<B1-Motion>', lambda e, p=pane: self._drag_motion(e, p), add='+')
        t.bind('<ButtonRelease-1>', lambda e, p=pane: self._drag_release(e, p), add='+')

    def _drag_press(self, e, pane):
        row = pane.tree.identify_row(e.y)
        if not row or row == '..':
            self._drag = None
            return None
        self._drag = dict(pane=pane, x=e.x_root, y=e.y_root, started=False, row=row, defer=None)
        sel = pane.tree.selection()
        if row in sel and len(sel) > 1 and not e.state & 5:
            self._drag['defer'] = row
            return 'break'
        return None

    def _drop_target_at(self, x_root: int, y_root: int, src: Optional[Pane]) -> Optional[dict]:
        """The pane / folder under the pointer that a drop would go INTO.
        Returns dict(pane, row, dest, label, whole) or None when dropping here is not possible.
        A folder row -> that folder. Anywhere else in the pane -> the folder the pane shows."""
        try:
            w = self.winfo_containing(x_root, y_root)
        except (KeyError, tk.TclError):
            w = None
        tab = self._tab_of(w)
        if tab is not None and tab is not self.cur:
            if not tab.connected:
                return None
            return dict(pane=None, tab=tab, row=None, whole=True, dest=tab.remote_path, label=tab.title)
        pane = self._pane_of(w)
        if pane is None or src is not None and pane is src:
            return None
        if pane is self.remote and not self.connected:
            return None
        row = ''
        if w is pane.tree:
            row = pane.tree.identify_row(y_root - pane.tree.winfo_rooty())
        if row == '..':
            row = ''
        meta = pane.row_meta.get(row) if row else None
        if row and not (meta and meta.get('is_dir')):
            row = ''
        if pane is self.remote:
            if row:
                return dict(pane=pane, row=row, whole=False, dest=core.rjoin(self.remote_path, row), label=row)
            here = self.remote_path
            return dict(pane=pane, row=None, whole=True, dest=here, label=posixpath.basename(here) or '/')
        if row:
            return dict(pane=pane, row=row, whole=False, dest=row, label=meta.get('name', row))
        here = self.local_path
        if not here:
            return None
        return dict(pane=pane, row=None, whole=True, dest=here, label=os.path.basename(here.rstrip('\\/')) or here)

    def _show_drop_target(self, target: Optional[dict]):
        """Highlight the folder (or pane) a drop would go into; clear everything else."""
        for p in self.panes:
            if target is not None and p is target['pane']:
                p.set_drop_target(target['row'], target['label'], target['whole'])
            else:
                p.clear_drop()
        for t in self.sessions:
            hot = target is not None and target.get('tab') is t
            t.tab.configure(border_color=th.RUST if hot else th.ACCENT if t is self.cur else th.BORDER)

    def _drag_motion(self, e, pane):
        d = self._drag
        if not d:
            return
        if not d['started']:
            if abs(e.x_root - d['x']) + abs(e.y_root - d['y']) < 10:
                return
            items = pane.selected() or [d['row']]
            d.update(started=True, items=items, target=None)
            g = tk.Toplevel(self)
            g.wm_overrideredirect(True)
            try:
                g.attributes('-topmost', True)
                g.attributes('-alpha', 0.9)
            except tk.TclError:
                pass
            lbl = f"{'↑' if pane is self.local else '↓'}  {len(items)} item{'s' if len(items) != 1 else ''}"
            tk.Label(g, text=lbl, bg='#a3e635', fg='#0b0f0a', padx=14, pady=7, font=self.tk_font).pack()
            self._ghost = g
        if self._ghost:
            self._ghost.geometry(f'+{e.x_root + 14}+{e.y_root + 10}')
        d['target'] = self._drop_target_at(e.x_root, e.y_root, pane)
        self._show_drop_target(d['target'])

    def _drag_cancel(self, event=None):
        """Escape (or anything that aborts the drag): forget it, nothing is transferred."""
        d, self._drag = self._drag, None
        if self._ghost:
            self._ghost.destroy()
            self._ghost = None
        self._show_drop_target(None)
        if d and d.get('started'):
            self.toast('Drag cancelled', 'Nothing was transferred.', 'info')

    def _drag_release(self, e, pane):
        d, self._drag = self._drag, None
        if not d:
            return
        if self._ghost:
            self._ghost.destroy()
            self._ghost = None
        self._show_drop_target(None)
        if not d['started']:
            if d['defer']:
                pane.tree.selection_set(d['defer'])
            return
        target = d.get('target')
        if target is None:
            return
        tab = target.get('tab')
        if tab is not None:
            if pane is self.local:
                with self.using(tab):
                    self.start_upload([p for p in d['items'] if os.path.exists(p)], tab.remote_path)
            else:
                self.copy_between_tabs(self._remote_items(d['items']), self.sess, tab)
            return
        if pane is self.local:
            self.start_upload([p for p in d['items'] if os.path.exists(p)], target['dest'])
        else:
            self.start_download(self._remote_items(d['items']), target['dest'])

    # -- drops from Windows Explorer ---------------------------------------------------------
    def _setup_external_drop(self):
        if not self.dnd_ok:
            return
        self._ext_target = None
        self._ext_bind(self.local, self.local.tree)
        for sess in self.sessions:
            self._ext_bind_session(sess)

    def _ext_bind_session(self, sess):
        self._ext_bind(sess.remote, sess.remote.tree, sess.remote_empty)

    def _ext_bind(self, *widgets):
        if not self.dnd_ok:
            return
        try:
            for w in widgets:
                w.drop_target_register(DND_FILES)
                w.dnd_bind('<<DropEnter>>', self._ext_move)
                w.dnd_bind('<<DropPosition>>', self._ext_move)
                w.dnd_bind('<<DropLeave>>', self._ext_leave)
                w.dnd_bind('<<Drop>>', self.on_external_drop)
        except Exception:
            self.dnd_ok = False

    def _ext_move(self, event):
        self._ext_target = self._drop_target_at(event.x_root, event.y_root, None)
        self._show_drop_target(self._ext_target)
        return 'copy' if self._ext_target is not None else 'refuse_drop'

    def _ext_leave(self, event):
        self._ext_target = None
        self._show_drop_target(None)
        return getattr(event, 'action', 'copy')

    def on_external_drop(self, event):
        try:
            paths = [p for p in self.tk.splitlist(event.data) if os.path.exists(p)]
        except Exception:
            paths = []
        target = self._ext_target
        if target is None and getattr(event, 'x_root', None) is not None:
            target = self._drop_target_at(event.x_root, event.y_root, None)
        elif target is None and self.connected:
            target = dict(pane=self.remote, row=None, whole=True, dest=self.remote_path,
                          label=posixpath.basename(self.remote_path) or '/')
        self._ext_target = None
        self._show_drop_target(None)
        if not paths:
            return 'copy'
        if target is None:
            if not self.connected:
                self.toast('Not connected', 'Connect to your server first, then drop the files.', 'info')
                self.show_card()
            return 'copy'
        if target.get('tab') is not None:
            with self.using(target['tab']):
                self.start_upload(paths, target['tab'].remote_path)
        elif target['pane'] is self.remote:
            self.start_upload(paths, target['dest'])
        else:
            self._copy_to_local(paths, target['dest'])
        return 'copy'

    def _copy_to_local(self, paths: List[str], dest: str):
        """Explorer -> PC pane: copy the dropped items into the highlighted PC folder."""
        import shutil
        self.transfers.log(f'Copying {len(paths)} item(s) into {dest}')

        def unique(path):
            if not os.path.exists(path):
                return path
            root, ext = os.path.splitext(path)
            n = 1
            while True:
                cand = f"{root} (copy{'' if n == 1 else ' ' + str(n)}){ext}"
                if not os.path.exists(cand):
                    return cand
                n += 1

        def work():
            done, errors = 0, []
            for p in paths:
                try:
                    target = unique(os.path.join(dest, os.path.basename(p.rstrip('\\/'))))
                    if os.path.isdir(p):
                        if os.path.abspath(dest).startswith(os.path.abspath(p) + os.sep):
                            raise OSError('cannot copy a folder into itself')
                        shutil.copytree(p, target)
                    else:
                        shutil.copy2(p, target)
                    done += 1
                    self.post(lambda t=target: self.transfers.log(f'Copied to {t}'))
                except Exception as ex:
                    errors.append(f'{os.path.basename(p)}: {ex}')

            def fin():
                self.local_refresh()
                if errors:
                    self.toast('Copy finished with errors', errors[0], 'error')
                else:
                    self.toast('Copied', f'{done} item(s) → {dest}', 'success')
            self.post(fin)
        self.spawn(work).start()

    def on_close(self):
        busy = [t for t in self.sessions if t.job and t.job.is_alive()]
        if busy:
            if not self.choose('Transfer running', 'A transfer is still running. Quit anyway? MadDrop remembers it and '
                               'offers to continue where it stopped the next time you open it.',
                               [('Keep going', False, 'plain'), ('Quit', True, 'danger')], icon='warn'):
                return
            for t in busy:
                t.cancel_event.set()
        n = sum(t.edit.count for t in self.sessions if t.edit)
        if n:
            if not self.choose('Files are open for editing',
                               f"{n} file{'s are' if n != 1 else ' is'} still being watched. Quit now and later saves "
                               f'are NOT uploaded.', [('Keep going', False, 'plain'), ('Quit', True, 'danger')],
                               icon='warn'):
                return
        for t in self.sessions:
            if t.edit:
                try:
                    t.edit.stop_all()
                except Exception:
                    pass
            if t.browser:
                try:
                    t.browser.close()
                except Exception:
                    pass
        self.destroy()

    # -- layout: draggable splits ------------------------------------------------------------
    def _mode_color(self, c):
        if isinstance(c, (tuple, list)):
            return c[1] if ctk.get_appearance_mode().lower() == 'dark' else c[0]
        return c

    def _restore_splits(self):
        try:
            self.update_idletasks()
            w = self.hsplit.winfo_width()
            fx = float(self.settings.get('split_x') or 0.5)
            if w > 100:
                self.hsplit.sash_place(0, int(w * min(0.8, max(0.2, fx))), 1)
            h = self.vsplit.winfo_height()
            ph = int(self.settings.get('split_y') or 0)
            if h > 200 and ph:
                self.vsplit.sash_place(0, 1, max(260, h - max(58, min(ph, h - 260))))
        except tk.TclError:
            pass

    def _save_splits(self):
        try:
            w = self.hsplit.winfo_width()
            if w > 100:
                self.settings['split_x'] = round(self.hsplit.sash_coord(0)[0] / w, 3)
            h = self.vsplit.winfo_height()
            y = self.vsplit.sash_coord(0)[1]
            if self.cur is not None and self.cur.transfers.expanded and h > 200:
                self.settings['split_y'] = max(58, h - y)
            self._save_settings()
        except (tk.TclError, IndexError):
            pass

    def _on_panel_toggle(self, panel):
        """Collapsing the Transfers panel gives its space back to the file panes."""
        if panel is not getattr(self.cur, 'transfers', None):
            return
        try:
            self.update_idletasks()
            h = self.vsplit.winfo_height()
            if panel.expanded:
                want = self._panel_h or int(self.settings.get('split_y') or 280)
                self.vsplit.sash_place(0, 1, max(260, h - want))
            else:
                self._panel_h = h - self.vsplit.sash_coord(0)[1]
                self.vsplit.sash_place(0, 1, h - 58)
        except tk.TclError:
            pass

    # -- speed limits ------------------------------------------------------------------------
    def apply_limits(self):
        core.UP_LIMIT.set_rate(int(self.settings.get('up_limit_kb') or 0) * 1024)
        core.DOWN_LIMIT.set_rate(int(self.settings.get('down_limit_kb') or 0) * 1024)

    def limits_text(self) -> str:
        up, down = int(self.settings.get('up_limit_kb') or 0), int(self.settings.get('down_limit_kb') or 0)
        bits = ([f'↑ max {fmt_speed(up * 1024)}'] if up else []) + ([f'↓ max {fmt_speed(down * 1024)}'] if down else [])
        return '  '.join(bits)

    # -- SSH keys / server identity ------------------------------------------------------------
    def browse_key(self):
        from tkinter import filedialog
        start = os.path.join(str(Path.home()), '.ssh')
        path = filedialog.askopenfilename(parent=self, title='Your private SSH key (not the .pub file)',
                                          initialdir=start if os.path.isdir(start) else str(Path.home()),
                                          filetypes=[('Private keys', 'id_* *.pem *.key'), ('All files', '*.*')])
        if path:
            if path.endswith('.pub'):
                path = path[:-4]
            self.v_key.set(path)

    def _trust_prompt(self, te: 'core.TrustError', retry: Callable):
        """First visit (or a changed key): show the server's fingerprint and let the user decide."""
        sess = self.sess
        sess.connecting = False
        self.card.connect_btn.configure(state='normal', text='Connect')
        self._set_status('off', 'Not connected')
        what = 'SSH host key' if te.kind == 'sftp' else 'TLS certificate'
        details = [f'Server:  {te.host}:{te.port}', f'{what}:  {te.key_type}'.rstrip(': '),
                   f'Fingerprint:  {te.fingerprint}']
        if te.detail:
            details.append(te.detail)
        if te.changed:
            details.append(f'Previously:  {te.old}')
            self.transfers.log(f'WARNING: {what} of {te.host}:{te.port} changed. Was {te.old}, now {te.fingerprint}')
            ok = self.choose(f'The {what} has CHANGED',
                             f'This is not the {what} {te.host} showed you before. It can mean someone is '
                             f'intercepting your connection (and your password). It can also be harmless: '
                             f'the host moved or reinstalled your server. If you did not expect a change, ask your '
                             f'host before going on.',
                             [('Cancel', False, 'plain'), ('Trust the new one', True, 'danger')],
                             details=details, icon='danger', width=560)
        else:
            self.transfers.log(f'New server identity for {te.host}:{te.port}: {te.fingerprint}')
            ok = self.choose('Trust this server?',
                             f'First time connecting to {te.host}. MadDrop remembers its {what} and will warn you '
                             f'if it ever changes - that is how you know nobody is listening in. Your host can '
                             f'confirm the fingerprint if you want to be sure.',
                             [('Cancel', False, 'plain'), ('Trust and connect', True, 'accent')],
                             details=details, icon='warn', width=560)
        if not ok:
            self.card.set_message('Not connected: server identity was not confirmed.', 'error')
            return
        core.TRUST.accept(te.kind, te.host, te.port, te.fingerprint, te.key_type)
        self.transfers.log(f'Trusted {te.host}:{te.port} ({te.fingerprint}).')
        retry()

    # -- right-click menus -------------------------------------------------------------------
    def _menu(self, parent=None) -> tk.Menu:
        dark = self.mode == 'dark'
        return tk.Menu(parent or self, tearoff=0, bg='#1a1f1c' if dark else '#ffffff',
                       fg='#e7ece8' if dark else '#16201a', activebackground='#a3e635', activeforeground='#0b0f0a',
                       disabledforeground='#5d6a62' if dark else '#a8b2ab', bd=1, relief='flat', font=self.tk_font)

    def _context_menu(self, name, pane, event):
        self.active_pane = name
        if event is not None:
            row = pane.tree.identify_row(event.y)
            if row and row != '..':
                if row not in pane.tree.selection():
                    pane.tree.selection_set(row)
            elif not row:
                pane.tree.selection_set(())
            x, y = event.x_root, event.y_root
        else:
            sel = pane.tree.selection()
            bbox = pane.tree.bbox(sel[0]) if sel else None
            x = pane.tree.winfo_rootx() + (bbox[0] + 40 if bbox else 40)
            y = pane.tree.winfo_rooty() + (bbox[1] + bbox[3] if bbox else 40)
        pane.tree.focus_set()
        m = self._menu()
        if name == 'local':
            self._local_menu(m, self.local_selected_paths())
        else:
            self._remote_menu(m, [e.name for e in self.selected_remote()])
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()
        return 'break'

    def _other_tabs(self):
        return [t for t in self.sessions if t is not self.cur and t.connected]

    def _local_menu(self, m: tk.Menu, sel: List[str]):
        on = 'normal' if self.connected else 'disabled'
        one = sel[0] if len(sel) == 1 else None
        if sel:
            m.add_command(label='  Upload to server', accelerator='Ctrl+U', state=on,
                          command=lambda: self.start_upload(sel, self.remote_path))
            others = self._other_tabs()
            if others:
                sub = self._menu(m)
                for t in others:
                    sub.add_command(label=f'  {t.title}  ({elide(t.remote_path, 40)})',
                                    command=lambda t=t: self._upload_to_tab(sel, t))
                m.add_cascade(label='  Upload to another tab', menu=sub)
            if one and os.path.isdir(one):
                m.add_command(label='  Deploy as mod (back up the old one)…', state=on,
                              command=lambda: self.deploy_mod(one))
            m.add_separator()
            if one and os.path.isfile(one):
                m.add_command(label='  Open', command=lambda: self._local_open_file(one, 'windows'))
                m.add_command(label='  Edit', command=lambda: self.edit_local(one))
                m.add_command(label='  Open with…', command=lambda: self.edit_local(one, force_ask=True))
            elif one:
                m.add_command(label='  Open folder', command=lambda: self.local_go(one))
            m.add_command(label='  Show in Explorer', command=lambda: self._safe(mt.show_in_folder, sel[0]))
            m.add_separator()
            m.add_command(label='  Rename…', accelerator='F2', state='normal' if one else 'disabled',
                          command=lambda: self.local_rename(one))
            m.add_command(label='  Delete (to Recycle Bin)…', accelerator='Del', command=lambda: self.local_delete(sel))
            m.add_command(label='  Copy path', command=lambda: self._copy_text('\n'.join(sel)))
            m.add_separator()
        m.add_command(label='  New folder…', command=self.local_newfolder,
                      state='normal' if self.local_path else 'disabled')
        m.add_command(label='  Refresh', accelerator='F5', command=self.local_refresh)
        folder = one if one and os.path.isdir(one) else self.local_path
        m.add_command(label='  Sync this folder with the server…', state=on if folder else 'disabled',
                      command=lambda: self.sync_folder(local=folder))

    def _remote_menu(self, m: tk.Menu, names: List[str]):
        ents = [self.remote_entries[n] for n in names if n in self.remote_entries]
        one = ents[0] if len(ents) == 1 else None
        paths = [core.rjoin(self.remote_path, e.name) for e in ents]
        if not self.connected:
            m.add_command(label='  Connect…', command=self.show_card)
            return
        if ents:
            m.add_command(label='  Download to PC', accelerator='Ctrl+D', command=self.download_selected)
            m.add_command(label='  Download to…', command=lambda: self._download_to(names))
            others = self._other_tabs()
            if others:
                sub = self._menu(m)
                for t in others:
                    sub.add_command(label=f'  {t.title}  ({elide(t.remote_path, 40)})',
                                    command=lambda t=t: self.copy_between_tabs(self._remote_items(names), self.sess, t))
                m.add_cascade(label='  Copy to another server tab', menu=sub)
            m.add_separator()
            if one and not one.is_dir:
                m.add_command(label='  Edit in place', accelerator='Enter', command=lambda: self.edit_selected(one.name))
                m.add_command(label='  Open with…', command=lambda: self.edit_selected(one.name, force_ask=True))
                m.add_command(label='  Preview', accelerator='Space', command=self.preview_selected)
                m.add_command(label='  Follow live (log viewer)…', command=lambda: self.follow_log(paths[0]))
            elif one:
                m.add_command(label='  Open', command=lambda: self.remote_go(paths[0]))
                m.add_command(label='  Back up on a schedule…', command=lambda: self.open_backups(paths[0]))
            m.add_separator()
            m.add_command(label='  Rename…', accelerator='F2', state='normal' if one else 'disabled',
                          command=self.rename_selected)
            m.add_command(label='  Delete…', accelerator='Del', command=self.delete_selected)
            m.add_command(label='  Permissions (chmod)…', command=lambda: self.permissions_dialog(ents))
            m.add_command(label='  Copy path', command=lambda: self._copy_text('\n'.join(paths)))
            m.add_separator()
        m.add_command(label='  New folder…', accelerator='Ctrl+N', command=self.remote_newfolder)
        m.add_command(label='  Refresh', accelerator='F5', command=self.remote_refresh)
        folder = paths[0] if one and one.is_dir else self.remote_path
        local_guess = os.path.join(self.local_path, posixpath.basename(folder)) if one and one.is_dir else None
        m.add_command(label='  Sync this folder with the PC…',
                      command=lambda: self.sync_folder(local=local_guess if local_guess and os.path.isdir(local_guess)
                                                       else None, remote=folder))

    def _safe(self, fn, *a):
        try:
            fn(*a)
        except Exception as e:
            self.toast('Could not do that', str(e), 'error')

    def _copy_text(self, text: str):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.toast('Copied', elide(text.replace('\n', '  ·  '), 70), 'info')

    def _local_open_file(self, path: str, editor: str):
        self._safe(mt.default_opener, path, editor)

    def edit_local(self, path: str, force_ask: bool = False):
        cmd = self.choose_program(path, force_ask)
        if cmd is not None:
            self._safe(self.opener_for(cmd, path), path)

    def _upload_to_tab(self, paths, tab):
        with self.using(tab):
            self.start_upload(paths, tab.remote_path)
        self.select_session(tab)

    def _download_to(self, names):
        from tkinter import filedialog
        folder = filedialog.askdirectory(parent=self, title='Download to which folder?',
                                         initialdir=self.local_path or str(Path.home()))
        if folder:
            self.start_download(self._remote_items(names), folder)

    def sync_folder(self, local: Optional[str] = None, remote: Optional[str] = None):
        if not self._need_connection():
            return
        d = SyncDialog(self)
        if local:
            d.v_local.set(local)
        if remote:
            d.v_remote.set(remote)
        return d

    # -- local file actions --------------------------------------------------------------------
    def local_rename(self, path: Optional[str]):
        if not path:
            return
        old = os.path.basename(path.rstrip('\\/'))
        new = self.prompt('Rename', f'New name for “{old}”:', old, 'Rename')
        if not new or new.strip() == old:
            return
        target = os.path.join(os.path.dirname(path.rstrip('\\/')), new.strip())
        if os.path.exists(target):
            self.toast('Name taken', f'“{new.strip()}” already exists here.', 'error')
            return
        try:
            os.rename(path, target)
        except OSError as e:
            self.toast('Could not rename', str(e), 'error')
            return
        self.local_refresh()

    def local_delete(self, paths: List[str]):
        if not paths:
            return
        names = [('[folder] ' if os.path.isdir(p) else '') + os.path.basename(p.rstrip('\\/')) for p in paths]
        bin_ = sys.platform == 'win32'
        ans = self.choose('Delete from this PC?',
                          ('These go to the Recycle Bin - you can restore them from there.' if bin_ else
                           'These will be deleted from this computer permanently.'),
                          [('Cancel', False, 'plain'),
                           (f"Delete {len(paths)} item{'s' if len(paths) != 1 else ''}", True, 'danger')],
                          details=names[:30], icon='danger')
        if not ans:
            return
        if getattr(self, '_local_deleting', False):
            self.toast('Still deleting', 'The last delete on this PC is still running.', 'info')
            return
        # In the background: Windows moves a big folder to the Recycle Bin file by file, which
        # froze the window until it was done. Windows shows its own progress window meanwhile.
        self._local_deleting = True
        self.transfers.log(f'Deleting {len(paths)} item(s) from this PC …')
        sess = self.sess

        def work():
            err = None
            try:
                mt.recycle(paths)
            except OSError as e:
                err = e

            def done():
                self._local_deleting = False
                if err is not None:
                    self.toast('Could not delete', str(err), 'error')
                else:
                    self.transfers.log(f'Deleted {len(paths)} item(s) from this PC.')
                self.local_refresh()
            self.post(done, sess)
        threading.Thread(target=work, daemon=True, name='maddrop-local-delete').start()

    # -- permissions -------------------------------------------------------------------------
    def permissions_dialog(self, ents):
        if not ents or not self._need_connection():
            return
        first = ents[0]
        start = first.mode if first.mode is not None else (0o755 if first.is_dir else 0o644)
        d = Dialog(self, 'Permissions', 470)
        body = ctk.CTkFrame(d, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
        title = first.name if len(ents) == 1 else f'{len(ents)} items'
        ctk.CTkLabel(body, text='Permissions', font=self.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')
        ctk.CTkLabel(body, text=f'{title}' + ('' if first.mode is not None or len(ents) > 1 else
                                              '  (the server did not report the current value)'),
                     font=self.f_small, text_color=th.MUTED, anchor='w').pack(fill='x', pady=(2, 10))
        grid = ctk.CTkFrame(body, fg_color=th.PANEL2, corner_radius=10)
        grid.pack(fill='x')
        bits = {}
        for c, head in enumerate(('', 'Read', 'Write', 'Execute')):
            ctk.CTkLabel(grid, text=head, font=self.f_tiny, text_color=th.MUTED).grid(row=0, column=c, padx=12,
                                                                                       pady=(8, 2))
        v_oct = tk.StringVar(value=f'{start & 0o777:03o}')
        busy = [False]

        def from_boxes():
            if busy[0]:
                return
            m = sum(b for b, v in bits.items() if v.get())
            busy[0] = True
            v_oct.set(f'{m:03o}')
            busy[0] = False

        def from_octal(*_):
            if busy[0]:
                return
            try:
                m = int(v_oct.get().strip() or '0', 8)
            except ValueError:
                return
            busy[0] = True
            for b, v in bits.items():
                v.set(bool(m & b))
            busy[0] = False
        for r, who in enumerate(('Owner', 'Group', 'Everyone'), start=1):
            ctk.CTkLabel(grid, text=who, font=self.f_base, text_color=th.TEXT, anchor='w', width=80).grid(
                row=r, column=0, padx=12, pady=4, sticky='w')
            for c in range(3):
                b = 1 << (8 - ((r - 1) * 3 + c))
                v = tk.BooleanVar(value=bool(start & b))
                bits[b] = v
                ctk.CTkCheckBox(grid, text='', variable=v, width=24, checkbox_width=20, checkbox_height=20,
                                fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, checkmark_color=th.ACCENT_TEXT,
                                command=from_boxes).grid(row=r, column=c + 1, pady=4)
        ctk.CTkFrame(grid, fg_color='transparent', height=6).grid(row=4, column=0)
        row = ctk.CTkFrame(body, fg_color='transparent')
        row.pack(fill='x', pady=(12, 0))
        ctk.CTkLabel(row, text='Number', font=self.f_base, text_color=th.TEXT).pack(side='left')
        ctk.CTkEntry(row, textvariable=v_oct, width=70, height=32, corner_radius=8, font=self.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).pack(side='left', padx=(8, 0))
        ctk.CTkLabel(row, text='755 = folders & scripts,  644 = normal files', font=self.f_small,
                     text_color=th.MUTED).pack(side='left', padx=(12, 0))
        v_oct.trace_add('write', from_octal)
        v_rec = tk.BooleanVar(value=False)
        if any(e.is_dir for e in ents):
            ctk.CTkCheckBox(body, text='Also everything inside the folder(s)  (folders get execute too)',
                            variable=v_rec, font=self.f_small, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                            text_color=th.TEXT, checkmark_color=th.ACCENT_TEXT, checkbox_width=18,
                            checkbox_height=18).pack(anchor='w', pady=(12, 0))
        btns = ctk.CTkFrame(d, fg_color='transparent')
        btns.pack(fill='x', padx=22, pady=(12, 20))
        result = {}

        def ok():
            try:
                result['mode'] = int(v_oct.get().strip(), 8) & 0o7777
            except ValueError:
                self.toast('Permissions', 'Use three digits from 0 to 7, like 755.', 'error')
                return
            result['rec'] = bool(v_rec.get())
            d.destroy()
        ctk.CTkButton(btns, text='Apply', height=36, corner_radius=10, font=self.f_bold, fg_color=th.ACCENT,
                      hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, command=ok).pack(side='right')
        ctk.CTkButton(btns, text='Cancel', height=36, corner_radius=10, font=self.f_bold, fg_color=th.PANEL3,
                      hover_color=th.BORDER, text_color=th.TEXT, command=d.destroy).pack(side='right', padx=(0, 8))
        d.run()
        if 'mode' not in result:
            return
        mode, rec = result['mode'], result['rec']
        here = self.remote_path
        targets = [(core.rjoin(here, e.name), e.is_dir) for e in ents]
        self.cancel_event.clear()

        def fn(r):
            n = 0
            stack = list(targets)
            while stack:
                if self.cancel_event.is_set():
                    raise core.CancelledError()
                path, is_dir = stack.pop()
                m = mode | (0o111 & ((mode & 0o444) >> 2)) if (is_dir and rec) else mode
                r.chmod(path, m)
                n += 1
                if is_dir and rec:
                    for e in r.listdir(path):
                        stack.append((core.rjoin(path, e.name), e.is_dir))
            return (n, r.listdir(here))
        self._browser_op(fn, lambda res: (self.transfers.log(f'Permissions set to {mode:03o} on {res[0]} item(s).'),
                                          self.toast('Permissions changed', f'{mode:03o} on {res[0]} item(s)',
                                                     'success'),
                                          self._show_remote(here, res[1])), what='Change permissions')

    # -- 7 Days to Die: deploy a mod with a backup -------------------------------------------
    def deploy_mod(self, path: str):
        """Upload a mod folder; if the server already has one with that name, first MOVE the old one
        into MadDrop_Backups/<name>_<date> next to the current folder (instant, nothing deleted)."""
        if not self._need_connection():
            return
        name = os.path.basename(path.rstrip('\\/'))
        here = self.remote_path
        ent = self.remote_entries.get(name)
        if ent is None:
            self.start_upload([path], here)
            return
        parent = posixpath.dirname(here.rstrip('/')) or '/'
        backup_root = core.rjoin(parent, 'MadDrop_Backups')
        stamp = time.strftime('%Y-%m-%d_%H%M%S')
        backup = core.rjoin(backup_root, f'{name}_{stamp}')
        if not self.choose('Deploy mod',
                           f'“{name}” is already on the server. MadDrop moves the current one to\n{backup}\n'
                           f'(outside the Mods folder, so the game will not load it twice), then uploads your '
                           f'folder fresh. To roll back, move it back.',
                           [('Cancel', False, 'plain'), ('Back up and deploy', True, 'accent')], icon='warn',
                           width=560):
            return
        src = core.rjoin(here, name)

        def fn(r):
            r.makedirs(backup_root)
            r.rename(src, backup)
            return r.listdir(here)

        def done(ents):
            self.transfers.log(f'Backed up {src} -> {backup}')
            self._show_remote(here, ents)
            self.start_upload([path], here)
        self._browser_op(fn, done, what='Back up the old mod')

    # -- updates -------------------------------------------------------------------------------
    def check_updates(self, manual: bool = False):
        if getattr(self, '_upd_busy', False):
            return
        self._upd_busy = True
        if manual:
            self.toast('Checking for updates…', f'github.com/{mad_update.REPO}', 'info')

        def work():
            try:
                info = mad_update.latest()
                err = None
            except Exception as e:
                info, err = None, e
            self.post(lambda: self._updates_checked(info, err, manual))
        self.spawn(work).start()

    def _updates_checked(self, info, err, manual):
        self._upd_busy = False
        if err is not None:
            if manual:
                self.toast('Could not check for updates', mad_update.describe_error(err), 'error')
            return
        if info is None:
            if manual:
                self.toast('No releases yet', f'Nothing is published on github.com/{mad_update.REPO} yet - '
                           f'you have the newest build.', 'info')
            return
        if not mad_update.is_newer(info['version'], core.APP_VERSION):
            if manual:
                self.toast('You are up to date', f'{th.APP_TITLE} {core.APP_VERSION} is the newest version.', 'success')
            return
        if not manual and info['version'] == self.settings.get('skip_version'):
            return
        notes = [ln for ln in (info.get('notes') or '').splitlines() if ln.strip()][:14]
        can_install = mad_update.can_self_update() and info.get('url')
        ans = self.choose(f'{th.APP_TITLE} {info["version"]} is available',
                          f'You have {core.APP_VERSION}. ' + ('Update now? MadDrop downloads it, restarts, and keeps '
                                                              'your sites, passwords and settings.' if can_install else
                                                              'Open the download page?'),
                          [('Later', None, 'plain'), ('Skip this version', 'skip', 'plain'),
                           ('Update now' if can_install else 'Open page', 'go', 'accent')],
                          details=notes or None, icon='', width=560)
        if ans == 'skip':
            self.settings['skip_version'] = info['version']
            self._save_settings()
        elif ans == 'go':
            if can_install:
                self._download_update(info)
            else:
                import webbrowser
                webbrowser.open(info.get('page') or f'https://github.com/{mad_update.REPO}/releases')

    def _download_update(self, info):
        if any(t.job and t.job.is_alive() for t in self.sessions):
            self.toast('Transfer running', 'Update after the transfer finishes.', 'info')
            return
        self.cur.transfers.log(f'Downloading MadDrop {info["version"]} …')
        self.toast('Downloading the update…', 'MadDrop restarts by itself when it is ready.', 'info')
        last = [0.0]

        def prog(done, total):
            now = time.time()
            if now - last[0] > 0.5 or done == total:
                last[0] = now
                pct = f' ({done * 100 // total}%)' if total else ''
                self.post(lambda: self.status_lbl.configure(text=f'Updating… {core.human_size(done)}{pct}'))

        def work():
            try:
                folder = mad_update.download_and_unpack(info, prog)
            except Exception as e:
                msg = mad_update.describe_error(e)
                self.post(lambda: (self.toast('Update failed', msg, 'error'), self._refresh_header()))
                return
            self.post(lambda: self._install_update(folder))
        self.spawn(work).start()

    def _install_update(self, folder):
        for t in self.sessions:
            if t.edit:
                try:
                    t.edit.stop_all()
                except Exception:
                    pass
        try:
            mad_update.install_and_restart(folder)
        except Exception as e:
            self.toast('Update failed', mad_update.describe_error(e), 'error')
            return
        self.destroy()

    # -- directory compare ---------------------------------------------------------------------
    def toggle_compare(self):
        self.compare_on = not getattr(self, 'compare_on', False)
        on = self.compare_on
        self.cmp_btn.configure(fg_color=th.ACCENT if on else 'transparent',
                               text_color=th.ACCENT_TEXT if on else th.TEXT,
                               image=self.icons.glyph('compare', 16, on_accent=on))
        self._refresh_compare()
        if on and not self.connected:
            self.toast('Compare is on', 'Connect to a server to see the differences.', 'info')

    def _compare_states(self):
        loc = {}
        if self.local_path:
            try:
                with os.scandir(self.local_path) as it:
                    for e in it:
                        try:
                            st = e.stat()
                            loc[e.name] = (e.is_dir(), st.st_size, int(st.st_mtime), e.path)
                        except OSError:
                            continue
            except OSError:
                pass
        rem = {n: (e.is_dir, e.size or 0, e.mtime) for n, e in self.remote_entries.items()}
        left, right = {}, {}
        for n, (is_dir, size, mtime, iid) in loc.items():
            o = rem.get(n)
            if o is None:
                left[iid] = 'cmp_only'
                continue
            if is_dir or o[0]:
                continue
            if size != o[1]:
                left[iid] = right[n] = 'cmp_diff'
            elif mtime and o[2] and abs(mtime - o[2]) > 120:
                if mtime > o[2]:
                    left[iid] = 'cmp_newer'
                else:
                    right[n] = 'cmp_newer'
        for n in rem:
            if n not in loc:
                right[n] = 'cmp_only'
        return left, right

    def _refresh_compare(self):
        if not hasattr(self, 'cmp_lbl') or self.cur is None:
            return
        on = getattr(self, 'compare_on', False) and self.connected and bool(self.local_path)
        left, right = self._compare_states() if on else ({}, {})
        for pane, states in ((self.local, left), (self.remote, right)):
            t = pane.tree
            for iid in t.get_children():
                tags = [x for x in t.item(iid, 'tags') if not str(x).startswith('cmp_')]
                if iid in states:
                    tags.append(states[iid])
                t.item(iid, tags=tags)
        if on:
            only = sum(1 for v in left.values() if v == 'cmp_only') + sum(1 for v in right.values() if v == 'cmp_only')
            diff = sum(1 for v in right.values() if v == 'cmp_diff')
            newer = sum(1 for v in list(left.values()) + list(right.values()) if v == 'cmp_newer')
            self.cmp_lbl.configure(text=(f'{diff} differ\n{only} one side\n{newer} newer' if left or right
                                         else 'Identical'))
        else:
            self.cmp_lbl.configure(text='')

    # -- bookmarks -----------------------------------------------------------------------------
    def _site_key(self) -> str:
        c = self.conn
        return f'{c.protocol}|{c.host.lower()}|{c.port}|{c.username}' if c else ''

    def _bookmarks(self) -> List[str]:
        return self.settings.setdefault('bookmarks', {}).setdefault(self._site_key(), [])

    def bookmark_here(self):
        if not self._need_connection():
            return
        bm = self._bookmarks()
        if self.remote_path in bm:
            bm.remove(self.remote_path)
            self.toast('Bookmark removed', self.remote_path, 'info')
        else:
            bm.append(self.remote_path)
            bm.sort(key=str.lower)
            self.toast('Bookmarked', f'{self.remote_path}  -  find it under the star.', 'success')
        self._save_settings()

    def bookmarks_menu(self):
        if not self._need_connection():
            return
        bm = self._bookmarks()
        m = self._menu()
        here = self.remote_path
        if here in bm:
            m.add_command(label='  Remove this folder from bookmarks', accelerator='Ctrl+B', command=self.bookmark_here)
        else:
            m.add_command(label='  Bookmark this folder', accelerator='Ctrl+B', command=self.bookmark_here)
        m.add_separator()
        if bm:
            for p in bm:
                m.add_command(label=('  ✔ ' if p == here else '      ') + p, command=lambda p=p: self.remote_go(p))
            m.add_separator()
            sub = self._menu(m)
            for p in bm:
                sub.add_command(label='  ' + p, command=lambda p=p: (self._bookmarks().remove(p), self._save_settings()))
            m.add_cascade(label='  Remove…', menu=sub)
        else:
            m.add_command(label='  No bookmarks for this server yet', state='disabled')
        x, y = self.winfo_pointerxy()
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    # -- live log ------------------------------------------------------------------------------
    def follow_log(self, path: str):
        if not self._need_connection():
            return
        return LogViewer(self, self.sess, path)

    # -- scheduled backups -------------------------------------------------------------------
    def _backup_jobs(self) -> List[dict]:
        return self.settings.setdefault('backups', [])

    def open_backups(self, prefill_remote: Optional[str] = None):
        return BackupsDialog(self, prefill_remote).run()

    def _backup_tick(self):
        try:
            for job in list(self._backup_jobs()):
                if job.get('windows_task') and mad_backup.can_schedule_windows():
                    continue          # Windows Task Scheduler runs this one
                if mad_backup.is_due(job) and job['id'] not in self._backups_running:
                    self.run_backup_job(job, manual=False)
        except Exception:
            traceback.print_exc()
        self._backup_after = self.after(60000, self._backup_tick)

    def run_backup_job(self, job: dict, manual: bool = True):
        if job['id'] in self._backups_running:
            if manual:
                self.toast('Already running', job['name'], 'info')
            return
        prof = self.store.get(job['site'])
        if not prof:
            self._backup_done(job, False, f'Saved site "{job["site"]}" no longer exists.', manual)
            return
        v = self.store.vault
        if not manual and self.store.has_password(job['site']) and v.uses_master and not v.unlocked:
            job['last_result'] = 'Waiting: unlock your master password (open the site once) to run it.'
            return
        pw = self._site_password(job['site'])
        if pw is None:
            self._backup_done(job, False, 'The saved password could not be read.', manual)
            return
        conn = core.ConnectionSettings(prof.get('protocol', 'SFTP'), prof['host'], int(prof.get('port') or 22),
                                       prof.get('username', ''), pw or '', key_file=prof.get('key_file', ''))
        self._backups_running.add(job['id'])
        app = self
        workers = int(self.v_workers.get())

        class Rep(core.Reporter):
            def log(self, m):
                if m.startswith(('Done', 'FAILED', 'Big file')) or 'connection' in m.lower() and 'fail' in m.lower():
                    app.post(lambda m=m: app.cur.transfers.log(f'[Backup {job["name"]}] {m}'), None)
        self.cur.transfers.log(f'[Backup {job["name"]}] Starting: {conn.host}:{job["remote"]} -> {job["local"]}')
        if manual:
            self.toast('Backup started', f'{job["name"]}: {job["remote"]} → {job["local"]}', 'info')

        def work():
            try:
                ok, msg = mad_backup.run_backup(job, conn, Rep(), workers=workers)
            except Exception as e:
                ok, msg = False, core.friendly_error(e, conn.host, conn.port, conn.protocol)
            self.post(lambda: self._backup_done(job, ok, msg, manual), None)
        threading.Thread(target=work, daemon=True, name='maddrop-backup').start()

    def _backup_done(self, job, ok, msg, manual):
        self._backups_running.discard(job['id'])
        job['last_run'] = int(time.time())
        job['last_result'] = ('OK: ' if ok else 'FAILED: ') + msg
        self._save_settings()
        self.cur.transfers.log(f'[Backup {job["name"]}] {job["last_result"]}')
        if ok:
            self.toast(f'Backup “{job["name"]}” done', msg, 'success')
        else:
            self.toast(f'Backup “{job["name"]}” failed', msg, 'error')
        dlg = getattr(self, '_backups_dialog', None)
        if dlg is not None:
            try:
                dlg.refresh()
            except Exception:
                pass


def site_label(job: dict) -> str:
    s = job.get('site', {})
    return f"{s.get('username', '')}@{s.get('host', '?')}" if s.get('username') else s.get('host', '?')


for _n in SESSION_ATTRS:
    setattr(App, _n, _S(_n))


class LogViewer(ctk.CTkToplevel):
    """Follow a server file live (like tail -f): a 7 Days to Die output_log, a server log...
    Uses its own connection, so browsing and transfers carry on meanwhile."""
    POLL = 2.0
    TAIL = 96 * 1024
    MAX_LINES = 20000

    def __init__(self, app, sess, path: str):
        super().__init__(app)
        self.app, self.sess, self.path = app, sess, path
        self.conn = sess.conn
        self.stop = threading.Event()
        self.paused = False
        self.lines = []
        self._partial = ''
        self.title(f'{posixpath.basename(path)} - live  ·  {th.APP_TITLE}')
        th.apply_icon(self)
        self.configure(fg_color=th.BG)
        self.geometry('1040x640')
        self.minsize(640, 360)
        top = ctk.CTkFrame(self, fg_color=th.PANEL, corner_radius=0)
        top.pack(fill='x')
        ctk.CTkLabel(top, text='', image=app.icons.glyph('log', 18)).pack(side='left', padx=(14, 6), pady=10)
        ctk.CTkLabel(top, text=elide(f'{self.conn.host}:{path}', 70), font=app.f_bold,
                     text_color=th.TEXT).pack(side='left')
        self.pause_btn = ctk.CTkButton(top, text='Pause', width=90, height=30, corner_radius=9, font=app.f_small,
                                       fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                       image=app.icons.glyph('pause', 13), compound='left', command=self.toggle)
        self.pause_btn.pack(side='right', padx=(6, 14))
        ctk.CTkButton(top, text='Clear', width=70, height=30, corner_radius=9, font=app.f_small, fg_color=th.PANEL3,
                      hover_color=th.BORDER, text_color=th.TEXT, command=self.clear).pack(side='right', padx=6)
        self.v_only = tk.StringVar(value='All lines')
        Segmented(top, app, ['All lines', 'Warnings', 'Errors'], variable=self.v_only, height=30, width=86,
                  command=lambda v: self.render()).pack(side='right', padx=6)
        self.find = ctk.CTkEntry(top, width=170, height=30, corner_radius=9, font=app.f_small, fg_color=th.PANEL2,
                                 border_color=th.BORDER, placeholder_text='Show lines with…')
        self.find.pack(side='right', padx=6)
        self.find.bind('<KeyRelease>', lambda e: self._find_soon())
        self._find_after = None
        self.text = ctk.CTkTextbox(self, font=app.f_mono, wrap='none', fg_color=th.PANEL2, text_color=th.TEXT,
                                   corner_radius=0)
        self.text.pack(fill='both', expand=True)
        tb = self.text._textbox
        tb.tag_configure('err', foreground='#f87171')
        tb.tag_configure('wrn', foreground='#fb923c')
        self.text.configure(state='disabled')
        self.status = ctk.CTkLabel(self, text='Connecting…', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.status.pack(fill='x', padx=12, pady=4)
        self.protocol('WM_DELETE_WINDOW', self.close)
        threading.Thread(target=self._run, daemon=True, name='maddrop-log').start()

    # -- worker thread
    def _run(self):
        r = None
        offset = None
        while not self.stop.is_set():
            try:
                if r is None or not r.connected:
                    r = core.make_remote(self.conn)
                    r.connect()
                st = r.stat_file(self.path)
                if st is None or st.is_dir:
                    self._ui(lambda: self.status.configure(text='The file is not there (yet) - still watching…'))
                else:
                    size = st.size or 0
                    if offset is None:
                        offset = max(0, size - self.TAIL)
                        first = offset > 0
                    else:
                        first = False
                    if size < offset:
                        offset = 0
                        self._ui(lambda: self._add('----- the file was restarted -----\n'))
                    if size > offset and not self.paused:
                        n = min(size - offset, 2 * 1024 * 1024)
                        data = r.read_range(self.path, offset, n)
                        offset += len(data)
                        text = data.decode('utf-8', errors='replace')
                        if first and '\n' in text:
                            text = text.split('\n', 1)[1]
                        self._ui(lambda t=text: self._add(t))
                        if offset < size:
                            continue
                    stamp = time.strftime('%H:%M:%S')
                    self._ui(lambda s=size, t=stamp: self.status.configure(
                        text=f"{'Paused' if self.paused else 'Following'}  ·  {core.human_size(s)}  ·  checked {t}"))
            except Exception as e:
                msg = core.friendly_error(e, self.conn.host, self.conn.port, self.conn.protocol)
                self._ui(lambda m=msg: self.status.configure(text=f'Reconnecting in 5 s - {m}'))
                try:
                    if r is not None:
                        r.close()
                except Exception:
                    pass
                r = None
                self.stop.wait(5)
                continue
            self.stop.wait(self.POLL)
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    def _ui(self, fn):
        if not self.stop.is_set():
            self.app.post(lambda: None if self.stop.is_set() else fn(), None)

    # -- UI
    @staticmethod
    def _kind(line: str) -> str:
        u = line.upper()
        if ' ERR ' in u or 'ERROR' in u or 'EXCEPTION' in u:
            return 'err'
        if ' WRN ' in u or 'WARN' in u:
            return 'wrn'
        return ''

    def _wanted(self, line: str) -> bool:
        mode = self.v_only.get()
        k = self._kind(line)
        if mode == 'Errors' and k != 'err':
            return False
        if mode == 'Warnings' and not k:
            return False
        f = self.find.get().strip().lower()
        return not f or f in line.lower()

    def _add(self, text: str):
        text = self._partial + text
        parts = text.split('\n')
        self._partial = parts.pop()
        new = [p.rstrip('\r') for p in parts]
        self.lines.extend(new)
        if len(self.lines) > self.MAX_LINES:
            del self.lines[:len(self.lines) - self.MAX_LINES]
            self.render()
            return
        self._append([ln for ln in new if self._wanted(ln)])

    def _append(self, lines):
        if not lines:
            return
        tb = self.text._textbox
        at_end = tb.yview()[1] > 0.995
        self.text.configure(state='normal')
        for ln in lines:
            tb.insert('end', ln + '\n', self._kind(ln) or ())
        self.text.configure(state='disabled')
        if at_end:
            tb.see('end')

    def render(self):
        self.text.configure(state='normal')
        self.text._textbox.delete('1.0', 'end')
        self.text.configure(state='disabled')
        self._append([ln for ln in self.lines if self._wanted(ln)])
        self.text._textbox.see('end')

    def _find_soon(self):
        if self._find_after:
            self.after_cancel(self._find_after)
        self._find_after = self.after(250, self.render)

    def toggle(self):
        self.paused = not self.paused
        self.pause_btn.configure(text='Resume' if self.paused else 'Pause',
                                 image=self.app.icons.glyph('play' if self.paused else 'pause', 13))

    def clear(self):
        self.lines.clear()
        self.render()

    def close(self):
        self.stop.set()
        self.destroy()


class BackupsDialog(Dialog):
    """Scheduled backups: a server folder copied to the PC on a timer, keeping the last N copies."""

    def __init__(self, app, prefill_remote: Optional[str] = None):
        super().__init__(app, 'Scheduled backups', 720)
        self.app = app
        app._backups_dialog = self
        head = ctk.CTkFrame(self, fg_color='transparent')
        head.pack(fill='x', padx=22, pady=(20, 4))
        ctk.CTkLabel(head, text='Scheduled backups', font=app.f_title, text_color=th.TEXT).pack(side='left')
        ctk.CTkButton(head, text='New backup', height=34, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                      hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, image=app.icons.glyph('plus', 15,
                      on_accent=True), compound='left', command=lambda: self.edit(None)).pack(side='right')
        ctk.CTkLabel(self, text='Copies a server folder (saves, configs, Mods…) to your PC into a new dated folder each '
                                'time and keeps the newest few. Runs while MadDrop is open - or always, with the '
                                'Windows Task Scheduler option.', font=app.f_small, text_color=th.MUTED,
                     justify='left', anchor='w', wraplength=670).pack(fill='x', padx=22)
        self.list = ctk.CTkScrollableFrame(self, fg_color=th.PANEL2, corner_radius=12, height=300)
        self.list.pack(fill='both', expand=True, padx=22, pady=12)
        btns = ctk.CTkFrame(self, fg_color='transparent')
        btns.pack(fill='x', padx=22, pady=(0, 18))
        ctk.CTkButton(btns, text='Close', height=36, corner_radius=10, font=app.f_bold, fg_color=th.PANEL3,
                      hover_color=th.BORDER, text_color=th.TEXT, command=self.destroy).pack(side='right')
        self.refresh()
        if prefill_remote:
            self.after(150, lambda: self.edit(None, prefill_remote))

    def destroy(self):
        if getattr(self.app, '_backups_dialog', None) is self:
            self.app._backups_dialog = None
        super().destroy()

    def refresh(self):
        for w in self.list.winfo_children():
            w.destroy()
        jobs = self.app._backup_jobs()
        if not jobs:
            ctk.CTkLabel(self.list, text='No backups yet. Press “New backup”, or right-click a server folder and '
                                         'choose “Back up on a schedule…”.', font=self.app.f_small,
                         text_color=th.MUTED, wraplength=600).pack(pady=40)
            return
        for job in jobs:
            self._row(job)

    def _when(self, job) -> str:
        how = (f"every day at {job.get('at', '03:00')}" if job.get('mode') != 'hours'
               else f"every {job.get('hours', 6)} hours")
        if not job.get('enabled', True):
            return 'Paused'
        nxt = mad_backup.next_run(job)
        return f"{how}  ·  next {nxt:%a %H:%M}" + ('  ·  Windows task' if job.get('windows_task') else '')

    def _row(self, job):
        a = self.app
        f = ctk.CTkFrame(self.list, fg_color=th.PANEL, corner_radius=10)
        f.pack(fill='x', padx=6, pady=5)
        f.columnconfigure(0, weight=1)
        running = job['id'] in a._backups_running
        ctk.CTkLabel(f, text=job['name'] + ('   (running…)' if running else ''), font=a.f_bold, text_color=th.TEXT,
                     anchor='w').grid(row=0, column=0, sticky='w', padx=12, pady=(8, 0))
        ctk.CTkLabel(f, text=elide(f"{job['site']}: {job['remote']}  →  {job['local']}", 90), font=a.f_small,
                     text_color=th.MUTED, anchor='w').grid(row=1, column=0, sticky='w', padx=12)
        res = job.get('last_result') or 'Not run yet'
        last = time.strftime('%b %d %H:%M', time.localtime(job['last_run'])) + ' - ' if job.get('last_run') else ''
        ctk.CTkLabel(f, text=self._when(job), font=a.f_small, text_color=th.TEXT, anchor='w').grid(
            row=2, column=0, sticky='w', padx=12)
        ctk.CTkLabel(f, text=elide(last + res, 95), font=a.f_small, anchor='w',
                     text_color=th.DANGER if res.startswith('FAILED') else th.MUTED).grid(
            row=3, column=0, sticky='w', padx=12, pady=(0, 8))
        bx = ctk.CTkFrame(f, fg_color='transparent')
        bx.grid(row=0, column=1, rowspan=4, padx=10)
        for text, cmd, kind in (('Run now', lambda: (a.run_backup_job(job, manual=True), self.refresh()), 'accent'),
                                ('Open folder', lambda: a._safe(mt.default_opener, job['local'], 'windows'), ''),
                                ('Edit', lambda: self.edit(job), ''), ('Delete', lambda: self.delete(job), 'danger')):
            ctk.CTkButton(bx, text=text, width=96, height=28, corner_radius=8, font=a.f_small,
                          fg_color=th.ACCENT if kind == 'accent' else th.PANEL3,
                          hover_color=th.ACCENT_HOVER if kind == 'accent' else th.BORDER,
                          text_color=th.ACCENT_TEXT if kind == 'accent' else (th.DANGER if kind == 'danger' else th.TEXT),
                          state='disabled' if running and text == 'Run now' else 'normal',
                          command=cmd).pack(pady=2)

    def delete(self, job):
        if not self.app.choose('Delete this backup job?', f"“{job['name']}” stops running. The backups already "
                               f"saved in {job['local']} are kept.", [('Cancel', False, 'plain'),
                                                                       ('Delete job', True, 'danger')], icon='warn'):
            return
        if job.get('windows_task'):
            mad_backup.remove_windows_task(job)
        self.app._backup_jobs().remove(job)
        self.app._save_settings()
        self.refresh()

    def edit(self, job, prefill_remote=None):
        a = self.app
        sites = a.store.names()
        if not sites:
            a.toast('Save the server first', 'Backups use a saved site (with its password). Connect with “Save as '
                                              'site” ticked, then try again.', 'info')
            return
        new = job is None
        if new:
            site = a.v_profile.get() if a.v_profile.get() in sites else sites[0]
            remote = prefill_remote or (a.remote_path if a.connected else '/')
            local = os.path.join(str(Path.home()), 'Documents', 'MadDrop Backups')
            job = mad_backup.new_job(posixpath.basename(remote.rstrip('/')) or site, site, remote, local)
        form = BackupForm(a, job, sites, new)
        form.run()
        if form.result is None:
            return
        old = dict(job)
        job.update(form.result)
        if new:
            a._backup_jobs().append(job)
        if mad_backup.can_schedule_windows():
            if old.get('windows_task') and (not job['windows_task'] or old['name'] != job['name']):
                mad_backup.remove_windows_task(old)
            if job['windows_task']:
                ok, msg = mad_backup.install_windows_task(job)
                if not ok:
                    job['windows_task'] = False
                    a.toast('Could not add the Windows task', msg, 'error')
        a._save_settings()
        self.refresh()


class BackupForm(Dialog):
    def __init__(self, app, job, sites, new):
        super().__init__(app, 'New backup' if new else 'Edit backup', 560)
        self.job = job
        body = ctk.CTkFrame(self, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=22, pady=(20, 6))
        ctk.CTkLabel(body, text='New backup' if new else 'Edit backup', font=app.f_title, text_color=th.TEXT,
                     anchor='w').pack(fill='x')

        def lab(t):
            ctk.CTkLabel(body, text=t, font=app.f_tiny, text_color=th.MUTED, anchor='w').pack(fill='x', pady=(12, 2))

        def entry(var, **k):
            e = ctk.CTkEntry(body, textvariable=var, height=34, corner_radius=9, font=app.f_base, fg_color=th.PANEL2,
                             border_color=th.BORDER, **k)
            e.pack(fill='x')
            return e
        self.v_name = tk.StringVar(value=job['name'])
        self.v_site = tk.StringVar(value=job['site'] if job['site'] in sites else sites[0])
        self.v_remote = tk.StringVar(value=job['remote'])
        self.v_local = tk.StringVar(value=job['local'])
        self.v_mode = tk.StringVar(value='Every N hours' if job.get('mode') == 'hours' else 'Daily')
        self.v_at = tk.StringVar(value=job.get('at', '03:00'))
        self.v_hours = tk.StringVar(value=str(job.get('hours', 6)))
        self.v_keep = tk.StringVar(value=str(job.get('keep', 7)))
        self.v_on = tk.BooleanVar(value=job.get('enabled', True))
        self.v_task = tk.BooleanVar(value=job.get('windows_task', False))
        lab('NAME')
        entry(self.v_name)
        lab('SAVED SITE')
        ctk.CTkOptionMenu(body, values=sites, variable=self.v_site, height=32, fg_color=th.PANEL3,
                          button_color=th.PANEL3, button_hover_color=th.BORDER, text_color=th.TEXT,
                          font=app.f_base, dynamic_resizing=False, width=516).pack(anchor='w')
        lab('SERVER FOLDER TO BACK UP')
        entry(self.v_remote, placeholder_text='/Saves')
        lab('PC FOLDER TO PUT THE COPIES IN')
        row = ctk.CTkFrame(body, fg_color='transparent')
        row.pack(fill='x')
        ctk.CTkEntry(row, textvariable=self.v_local, height=34, corner_radius=9, font=app.f_base, fg_color=th.PANEL2,
                     border_color=th.BORDER).pack(side='left', fill='x', expand=True)
        ctk.CTkButton(row, text='Browse…', width=86, height=34, corner_radius=9, font=app.f_small, fg_color=th.PANEL3,
                      hover_color=th.BORDER, text_color=th.TEXT, command=self._browse).pack(side='left', padx=(6, 0))
        lab('WHEN')
        when = ctk.CTkFrame(body, fg_color='transparent')
        when.pack(fill='x')
        Segmented(when, app, ['Daily', 'Every N hours'], variable=self.v_mode, height=32, width=120).pack(side='left')
        ctk.CTkLabel(when, text='at', font=app.f_base, text_color=th.TEXT).pack(side='left', padx=(12, 4))
        ctk.CTkEntry(when, textvariable=self.v_at, width=64, height=32, corner_radius=8, font=app.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).pack(side='left')
        ctk.CTkLabel(when, text='or every', font=app.f_base, text_color=th.TEXT).pack(side='left', padx=(12, 4))
        ctk.CTkEntry(when, textvariable=self.v_hours, width=44, height=32, corner_radius=8, font=app.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).pack(side='left')
        ctk.CTkLabel(when, text='h', font=app.f_base, text_color=th.TEXT).pack(side='left', padx=(4, 0))
        lab('KEEP THE NEWEST')
        k = ctk.CTkFrame(body, fg_color='transparent')
        k.pack(fill='x')
        ctk.CTkEntry(k, textvariable=self.v_keep, width=60, height=32, corner_radius=8, font=app.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).pack(side='left')
        ctk.CTkLabel(k, text='copies (older ones are deleted from the PC folder)', font=app.f_small,
                     text_color=th.MUTED).pack(side='left', padx=8)
        ctk.CTkSwitch(body, text='Enabled', variable=self.v_on, font=app.f_base, progress_color=th.ACCENT,
                      text_color=th.TEXT).pack(anchor='w', pady=(14, 0))
        sw = ctk.CTkSwitch(body, text='Also run when MadDrop is closed (Windows Task Scheduler)', variable=self.v_task,
                           font=app.f_base, progress_color=th.ACCENT, text_color=th.TEXT)
        sw.pack(anchor='w', pady=(8, 0))
        if not mad_backup.can_schedule_windows():
            sw.configure(state='disabled')
        btns = ctk.CTkFrame(self, fg_color='transparent')
        btns.pack(fill='x', padx=22, pady=(14, 20))
        ctk.CTkButton(btns, text='Save', height=36, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                      hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, command=self._ok).pack(side='right')
        ctk.CTkButton(btns, text='Cancel', height=36, corner_radius=10, font=app.f_bold, fg_color=th.PANEL3,
                      hover_color=th.BORDER, text_color=th.TEXT, command=self._cancel).pack(side='right', padx=(0, 8))

    def _browse(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(parent=self, title='Where should the backups go?',
                                    initialdir=self.v_local.get() or str(Path.home()))
        if d:
            self.v_local.set(d)

    def _ok(self):
        a = self.app
        try:
            hh, mm = [int(x) for x in self.v_at.get().strip().split(':')]
            assert 0 <= hh < 24 and 0 <= mm < 60
            hours = max(1, int(self.v_hours.get()))
            keep = max(1, int(self.v_keep.get()))
        except (ValueError, AssertionError):
            a.toast('Check the times', 'Time like 03:00, hours and copies as whole numbers.', 'error')
            return
        name = self.v_name.get().strip()
        remote = core.norm_remote(self.v_remote.get().strip() or '/')
        local = self.v_local.get().strip()
        if not name or not local:
            a.toast('Missing details', 'Give the backup a name and a PC folder.', 'error')
            return
        if any(j is not self.job and j['name'] == name for j in a._backup_jobs()):
            a.toast('Name taken', 'Another backup already uses that name.', 'error')
            return
        mode = 'hours' if self.v_mode.get().startswith('Every') else 'daily'
        changed_when = (mode != self.job.get('mode') or f'{hh:02d}:{mm:02d}' != self.job.get('at')
                        or hours != self.job.get('hours'))
        self.result = {'name': name, 'site': self.v_site.get(), 'remote': remote, 'local': local, 'mode': mode,
                       'at': f'{hh:02d}:{mm:02d}', 'hours': hours, 'keep': keep, 'enabled': bool(self.v_on.get()),
                       'windows_task': bool(self.v_task.get())}
        if changed_when and not self.job.get('last_run'):
            self.result['last_run'] = 0
        self.destroy()


ADOPTED = ''


SEARCH_DEPTH = 3          # folders below each place searched for earlier saved data
SEARCH_LIMIT = 20000      # folders looked at, at most (first start only - keeps it quick)


def _find_old_data(home: Path, data: Path) -> Optional[Path]:
    """The folder holding the most recently used sites file of an earlier MadDrop / ModDrop:
    this program's folder and the ones around it, then Downloads, Desktop and Documents (also
    under OneDrive), up to SEARCH_DEPTH folders down - unzipped versions sit in folders like
    Downloads\\MadDrop-v3-source\\MadDrop."""
    up = Path.home()
    places = [home, home.parent, home.parent.parent]
    for name in ('Downloads', 'Desktop', 'Documents'):
        places += [up / name, up / 'OneDrive' / name]
    found, seen, budget = [], set(), [SEARCH_LIMIT]

    def walk(d: Path, depth: int):
        if budget[0] <= 0 or depth < 0:
            return
        try:
            key = d.resolve()
        except OSError:
            return
        if key in seen or key == data.resolve():
            return
        seen.add(key)
        budget[0] -= 1
        f = d / core.PROFILE_FILE_NAME
        try:
            if f.is_file():
                found.append(f)
            subs = [e for e in os.scandir(d) if e.is_dir(follow_symlinks=False) and not e.name.startswith('.')]
        except OSError:
            return
        for e in subs:
            walk(Path(e.path), depth - 1)
    for p in places:
        walk(p, SEARCH_DEPTH)

    def has_sites(f: Path) -> bool:
        try:
            with open(f, encoding='utf-8') as fh:
                return bool((json.load(fh) or {}).get('profiles'))
        except (OSError, ValueError, AttributeError):
            return False
    good = [f for f in found if has_sites(f)] or found
    if not good:
        return None
    return max(good, key=lambda f: f.stat().st_mtime).parent


def _adopt_old_data(home: Optional[Path] = None, data: Optional[Path] = None):
    """First start with nothing in data_dir(): copy in the saved sites, passwords, settings,
    unfinished transfers and trusted servers of the most recently used earlier copy, so a new
    version (or a fresh unzip) starts with everything already there. Passwords come along too:
    they are encrypted for the Windows account, not for a folder."""
    global ADOPTED
    home = home or core.app_dir()
    data = data or core.data_dir()
    if (data / core.PROFILE_FILE_NAME).exists():
        return
    src = _find_old_data(home, data)
    if src is None:
        return
    import shutil
    try:
        for name in (core.PROFILE_FILE_NAME, mt.QUEUE_FILE_NAME, core.KNOWN_HOSTS_FILE_NAME):
            if (src / name).is_file() and not (data / name).exists():
                shutil.copy2(src / name, data / name)
        ADOPTED = str(src)
    except OSError:
        pass


def main():
    try:
        _adopt_old_data()
    except Exception:
        traceback.print_exc()
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('MadDrop.MadDrop')
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    ctk.set_default_color_theme('green')
    App().mainloop()

