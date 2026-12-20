"""MadDrop - reusable widgets: dialogs, toasts, tooltips, the file pane."""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import customtkinter as ctk
from PIL import ImageTk

import moddrop_theme as th


class Icons:
    """Caches Pillow-drawn icons as Tk images (for the ttk lists) and CTkImages (for buttons)."""
    def __init__(self):
        self._tk = {}
        self._ctk = {}

    def tree(self, kind: str, size: int = 20) -> ImageTk.PhotoImage:
        key = (kind, size)
        if key not in self._tk:
            self._tk[key] = ImageTk.PhotoImage(th.make_icon(kind, size))
        return self._tk[key]

    def glyph(self, name: str, size: int = 18, on_accent: bool = False, color=None) -> ctk.CTkImage:
        key = (name, size, on_accent, color)
        if key not in self._ctk:
            if color:
                light = dark = th.make_glyph(name, color, size * 2)
            elif on_accent:
                light, dark = th.make_glyph(name, '#ffffff', size * 2), th.make_glyph(name, '#0b0f0a', size * 2)
            else:
                light, dark = (th.make_glyph(name, '#16201a', size * 2),
                               th.make_glyph(name, '#e7ece8', size * 2))
            self._ctk[key] = ctk.CTkImage(light_image=light, dark_image=dark, size=(size, size))
        return self._ctk[key]


class Tooltip:
    def __init__(self, widget, text: str):
        self.widget, self.text, self.tip, self._job = widget, text, None, None
        widget.bind('<Enter>', self._enter, add='+')
        widget.bind('<Leave>', self._leave, add='+')
        widget.bind('<ButtonPress>', self._leave, add='+')

    def _enter(self, _e=None):
        self._job = self.widget.after(550, self._show)

    def _leave(self, _e=None):
        if self._job:
            self.widget.after_cancel(self._job)
            self._job = None
        if self.tip:
            self.tip.destroy()
            self.tip = None

    def _show(self):
        try:
            x = self.widget.winfo_rootx() + 4
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f'+{x}+{y}')
            tk.Label(self.tip, text=self.text, bg='#0b0d0c', fg='#e7ece8', padx=8, pady=4, relief='solid',
                     borderwidth=1).pack()
        except tk.TclError:
            pass


class Dialog(ctk.CTkToplevel):
    """Modal dialog. `result` holds the chosen value."""
    def __init__(self, app, title: str, width: int = 460):
        super().__init__(app)
        self.app = app
        self.result = None
        self.title(title)
        th.apply_icon(self)
        self.configure(fg_color=th.PANEL)
        self.resizable(False, False)
        self.transient(app)
        self.width = width
        self.protocol('WM_DELETE_WINDOW', self._cancel)
        self.bind('<Escape>', lambda e: self._cancel())

    def _cancel(self):
        self.result = None
        self.destroy()

    def present(self):
        self.update_idletasks()
        w, h = self.width, self.winfo_reqheight()
        x = self.app.winfo_rootx() + (self.app.winfo_width() - w) // 2
        y = self.app.winfo_rooty() + max(40, (self.app.winfo_height() - h) // 3)
        self.geometry(f'{w}x{h}+{x}+{y}')
        self.after(80, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except tk.TclError:
            pass

    def run(self):
        self.present()
        self.wait_window()
        return self.result


def choose(app, title: str, message: str, buttons: Sequence[Tuple[str, object, str]],
           details: Optional[List[str]] = None, icon: str = '', width: int = 480):
    """buttons: (label, value, style) with style in 'accent' | 'danger' | 'plain'. Returns value (None=closed)."""
    d = Dialog(app, title, width)
    body = ctk.CTkFrame(d, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
    head = ctk.CTkFrame(body, fg_color='transparent')
    head.pack(fill='x')
    if icon:
        col = {'warn': th.RUST, 'danger': th.DANGER, 'info': th.ACCENT}.get(icon, th.ACCENT)
        ctk.CTkLabel(head, text={'warn': '!', 'danger': '!', 'info': 'i'}.get(icon, 'i'), width=30, height=30,
                     corner_radius=15, fg_color=col, text_color=th.ACCENT_TEXT,
                     font=app.f_bold).pack(side='left', padx=(0, 12))
    ctk.CTkLabel(head, text=title, font=app.f_title, text_color=th.TEXT, anchor='w').pack(side='left')
    ctk.CTkLabel(body, text=message, font=app.f_base, text_color=th.MUTED, justify='left', anchor='w',
                 wraplength=width - 60).pack(fill='x', pady=(12, 0))
    if details:
        box = ctk.CTkTextbox(body, height=min(170, 22 * (len(details) + 1)), fg_color=th.PANEL2,
                             text_color=th.TEXT, font=app.f_mono, corner_radius=8)
        box.pack(fill='x', pady=(12, 0))
        box.insert('1.0', '\n'.join(details))
        box.configure(state='disabled')
    row = ctk.CTkFrame(d, fg_color='transparent')
    row.pack(fill='x', padx=22, pady=(16, 20))

    def pick(v):
        d.result = v
        d.destroy()
    for label, value, style in reversed(list(buttons)):
        kw = dict(fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT)
        if style == 'accent':
            kw = dict(fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT)
        elif style == 'danger':
            kw = dict(fg_color=th.DANGER, hover_color=('#991b1b', '#ef4444'), text_color=('#ffffff', '#0b0f0a'))
        ctk.CTkButton(row, text=label, height=36, corner_radius=10, font=app.f_bold,
                      command=lambda v=value: pick(v), **kw).pack(side='right', padx=(8, 0))
    return d.run()


def open_with(app, filename: str, programs: Sequence[Tuple[str, str]], remember_ext: str = '',
              current: str = '') -> Optional[Tuple[str, bool]]:
    """"Which program should open this file?" Returns (command, remember) or None if closed.
    programs: (label, command) as from mod_tools.installed_programs(); 'Other program…' lets the
    user pick any .exe. remember_ext ('.xml'): show "Always use this for .xml files"."""
    d = Dialog(app, 'Open with', 460)
    body = ctk.CTkFrame(d, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=22, pady=(20, 4))
    ctk.CTkLabel(body, text='Open with', font=app.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')
    ctk.CTkLabel(body, text=f'Which program should open {filename}? Every time you save in it, the file is '
                            f'uploaded back to the server.', font=app.f_base, text_color=th.MUTED,
                 justify='left', anchor='w', wraplength=410).pack(fill='x', pady=(8, 10))
    v_remember = tk.BooleanVar(value=False)
    d.buttons = []

    def pick(cmd):
        d.result = (cmd, bool(v_remember.get()))
        d.destroy()

    def other():
        from tkinter import filedialog
        path = filedialog.askopenfilename(parent=d, title='Choose a program',
                                          filetypes=[('Programs', '*.exe'), ('All files', '*.*')])
        if path:
            pick(path)
    for label, cmd in programs:
        accent = cmd == current
        b = ctk.CTkButton(body, text=label + ('   (last used)' if accent else ''), height=38, corner_radius=10,
                          anchor='w', font=app.f_bold if accent else app.f_base,
                          fg_color=th.ACCENT if accent else th.PANEL3,
                          hover_color=th.ACCENT_HOVER if accent else th.BORDER,
                          text_color=th.ACCENT_TEXT if accent else th.TEXT, command=lambda c=cmd: pick(c))
        b.pack(fill='x', pady=3)
        d.buttons.append((label, b))
    b = ctk.CTkButton(body, text='Other program…', height=38, corner_radius=10, anchor='w', font=app.f_base,
                      fg_color='transparent', border_width=1, border_color=th.BORDER, hover_color=th.PANEL3,
                      text_color=th.TEXT, command=other)
    b.pack(fill='x', pady=(3, 0))
    d.buttons.append(('Other program…', b))
    if remember_ext:
        ctk.CTkCheckBox(body, text=f'Always use this for {remember_ext} files (change it in Settings)',
                        variable=v_remember, font=app.f_small, text_color=th.MUTED, checkbox_width=18,
                        checkbox_height=18).pack(anchor='w', pady=(12, 0))
    d.v_remember = v_remember
    row = ctk.CTkFrame(d, fg_color='transparent')
    row.pack(fill='x', padx=22, pady=(12, 18))
    ctk.CTkButton(row, text='Cancel', height=34, corner_radius=10, font=app.f_bold, fg_color=th.PANEL3,
                  hover_color=th.BORDER, text_color=th.TEXT, command=d._cancel).pack(side='right')
    app._open_with_dlg = d
    return d.run()


def conflict_dialog(app, c) -> Tuple[str, bool]:
    """'This file already exists' dialog. Returns (action, apply_to_all) with action one of
    overwrite / skip / newer / rename / cancel. Closing the window = skip this one file."""
    from mod_core import human_size, fmt_time
    d = Dialog(app, 'File already exists', 560)
    app._conflict_dlg = d
    body = ctk.CTkFrame(d, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
    head = ctk.CTkFrame(body, fg_color='transparent')
    head.pack(fill='x')
    ctk.CTkLabel(head, text='!', width=30, height=30, corner_radius=15, fg_color=th.RUST,
                 text_color=th.ACCENT_TEXT, font=app.f_bold).pack(side='left', padx=(0, 12))
    ctk.CTkLabel(head, text='This file already exists', font=app.f_title, text_color=th.TEXT,
                 anchor='w').pack(side='left')
    up = c.direction == 'upload'
    ctk.CTkLabel(body, text=c.name, font=app.f_mono, text_color=th.TEXT, anchor='w', justify='left',
                 wraplength=510).pack(fill='x', pady=(12, 2))
    ctk.CTkLabel(body, text='It is already on the server. What should happen to it?' if up
                 else 'It is already in that folder on your PC. What should happen to it?',
                 font=app.f_base, text_color=th.MUTED, anchor='w', justify='left', wraplength=510).pack(fill='x')
    grid = ctk.CTkFrame(body, fg_color=th.PANEL2, corner_radius=10)
    grid.pack(fill='x', pady=(12, 0))
    grid.columnconfigure((0, 1), weight=1, uniform='c')

    def when(ts):
        return fmt_time(ts) if ts else 'unknown'
    newer = None
    if c.src_mtime and c.dst_mtime:
        newer = 'new' if c.src_mtime > c.dst_mtime + 2 else 'old' if c.src_mtime < c.dst_mtime - 2 else None
    cols = (('Existing file ' + ('on the server' if up else 'on your PC'), c.dst_size, c.dst_mtime,
             'newer' if newer == 'old' else ''),
            ('New file ' + ('from your PC' if up else 'from the server'), c.src_size, c.src_mtime,
             'newer' if newer == 'new' else ''))
    for i, (title, size, ts, tag) in enumerate(cols):
        f = ctk.CTkFrame(grid, fg_color='transparent')
        f.grid(row=0, column=i, sticky='nsew', padx=14, pady=10)
        ctk.CTkLabel(f, text=title, font=app.f_bold, text_color=th.TEXT, anchor='w').pack(fill='x')
        ctk.CTkLabel(f, text=f'Size: {human_size(size)}   ({size:,} bytes)', font=app.f_small,
                     text_color=th.MUTED, anchor='w').pack(fill='x', pady=(4, 0))
        ctk.CTkLabel(f, text=f'Modified: {when(ts)}' + ('   · newer' if tag else ''), font=app.f_small,
                     text_color=th.ACCENT if tag else th.MUTED, anchor='w').pack(fill='x')
    all_var = tk.BooleanVar(value=False)
    ctk.CTkCheckBox(body, text='Apply to all remaining conflicts in this batch', variable=all_var,
                    font=app.f_base, text_color=th.TEXT, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                    checkmark_color=th.ACCENT_TEXT).pack(anchor='w', pady=(14, 0))
    d.all_var = all_var
    btns = ctk.CTkFrame(d, fg_color='transparent')
    btns.pack(fill='x', padx=22, pady=(14, 20))

    def pick(action):
        d.result = (action, bool(all_var.get()) and action != 'cancel')
        d.destroy()
    plain = dict(fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT)
    acc = dict(fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT)
    dang = dict(fg_color='transparent', hover_color=th.PANEL3, text_color=th.DANGER, border_width=1,
                border_color=th.DANGER)
    r1 = ctk.CTkFrame(btns, fg_color='transparent')
    r1.pack(fill='x')
    r2 = ctk.CTkFrame(btns, fg_color='transparent')
    r2.pack(fill='x', pady=(8, 0))
    for row, label, action, kw in ((r1, 'Overwrite', 'overwrite', acc), (r1, 'Skip', 'skip', plain),
                                   (r1, 'Overwrite if newer', 'newer', plain),
                                   (r2, 'Rename (keep both)', 'rename', plain)):
        b = ctk.CTkButton(row, text=label, height=36, corner_radius=10, font=app.f_bold,
                          command=lambda a=action: pick(a), **kw)
        b.pack(side='left', padx=(0, 8))
        setattr(d, 'btn_' + action, b)
    d.btn_cancel = ctk.CTkButton(r2, text='Cancel batch', height=36, corner_radius=10, font=app.f_bold,
                                 command=lambda: pick('cancel'), **dang)
    d.btn_cancel.pack(side='right')
    d.pick = pick
    try:
        res = d.run()
    finally:
        app._conflict_dlg = None
    return res if res else ('skip', False)


def prompt(app, title: str, label: str, initial: str = '', ok: str = 'OK') -> Optional[str]:
    d = Dialog(app, title, 420)
    body = ctk.CTkFrame(d, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
    ctk.CTkLabel(body, text=title, font=app.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')
    ctk.CTkLabel(body, text=label, font=app.f_base, text_color=th.MUTED, anchor='w', justify='left',
                 wraplength=370).pack(fill='x', pady=(8, 8))
    var = tk.StringVar(value=initial)
    ent = ctk.CTkEntry(body, textvariable=var, height=38, corner_radius=10, font=app.f_base, fg_color=th.PANEL2,
                       border_color=th.BORDER)
    ent.pack(fill='x')
    row = ctk.CTkFrame(d, fg_color='transparent')
    row.pack(fill='x', padx=22, pady=(16, 20))

    def done(v):
        d.result = v
        d.destroy()
    ctk.CTkButton(row, text=ok, height=36, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                  hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT,
                  command=lambda: done(var.get())).pack(side='right', padx=(8, 0))
    ctk.CTkButton(row, text='Cancel', height=36, corner_radius=10, font=app.f_bold, fg_color=th.PANEL3,
                  hover_color=th.BORDER, text_color=th.TEXT, command=lambda: done(None)).pack(side='right')
    ent.bind('<Return>', lambda e: done(var.get()))
    d.after(150, lambda: (ent.focus_set(), ent.select_range(0, 'end')))
    return d.run()


class Toasts:
    def __init__(self, app):
        self.app = app
        self.items = []

    def show(self, title: str, message: str = '', kind: str = 'success', seconds: float = 4.5):
        app = self.app
        col = {'success': th.ACCENT, 'error': th.DANGER, 'warn': th.RUST, 'info': th.MUTED}.get(kind, th.ACCENT)
        glyph = {'success': 'check', 'error': 'x', 'warn': 'x', 'info': 'check'}.get(kind, 'check')
        t = ctk.CTkFrame(app, fg_color=th.PANEL2, corner_radius=12, border_width=1, border_color=col, width=340,
                         height=10)
        strip = ctk.CTkFrame(t, fg_color=col, width=6, height=10, corner_radius=3)
        strip.pack(side='left', fill='y', padx=(8, 0), pady=8)
        txt = ctk.CTkFrame(t, fg_color='transparent', height=10)
        txt.pack(side='left', fill='both', expand=True, padx=12, pady=10)
        ctk.CTkLabel(txt, text=title, font=app.f_bold, text_color=th.TEXT, anchor='w').pack(fill='x')
        if message:
            ctk.CTkLabel(txt, text=message, font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                         wraplength=290).pack(fill='x')
        ctk.CTkLabel(t, text='', image=app.icons.glyph(glyph, 16, color='#4d7c0f' if kind == 'success'
                                                       else '#f87171' if kind == 'error' else '#f97316'),
                     width=24).pack(side='right', padx=(0, 12))
        for w in (t, txt):
            w.bind('<Button-1>', lambda e, t=t: self.dismiss(t))
        self.items.append(t)
        self._layout()
        t.lift()
        t._after_id = t.after(int(seconds * 1000), lambda: self.dismiss(t))
        return t

    def clear(self):
        for t in list(self.items):
            try:
                t.after_cancel(t._after_id)
            except Exception:
                pass
        self.items.clear()

    def dismiss(self, t):
        if t in self.items:
            self.items.remove(t)
            try:
                t.destroy()
            except tk.TclError:
                pass
            self._layout()

    def _layout(self):
        y = 20
        for t in reversed(self.items):
            t.update_idletasks()
            t.place(relx=1.0, rely=1.0, x=-22, y=-y, anchor='se')
            t.lift()
            y += t.winfo_reqheight() + 10


class Pane(ctk.CTkFrame):
    """A titled file list: toolbar, path box, breadcrumbs, striped Treeview, footer."""

    def __init__(self, app, title: str, subtitle: str, toolbar: List[Tuple[str, str, Callable]],
                 on_open: Callable[[str], None], on_go: Callable[[str], None], on_up: Callable[[], None],
                 on_selection: Optional[Callable[[], None]] = None):
        super().__init__(app, fg_color=th.PANEL, corner_radius=16, border_width=1, border_color=th.BORDER)
        self.app, self.on_open, self.on_go, self.on_up = app, on_open, on_go, on_up
        self.on_selection = on_selection
        self.row_meta = {}
        self.rows_order = []
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)

        head = ctk.CTkFrame(self, fg_color='transparent')
        head.grid(row=0, column=0, sticky='ew', padx=14, pady=(12, 4))
        self.title_lbl = ctk.CTkLabel(head, text=title, font=app.f_head, text_color=th.TEXT)
        self.title_lbl.pack(side='left')
        self.sub_lbl = ctk.CTkLabel(head, text=subtitle, font=app.f_small, text_color=th.MUTED)
        self.sub_lbl.pack(side='left', padx=(10, 0), pady=(3, 0))
        self.toolbar = ctk.CTkFrame(head, fg_color='transparent')
        self.toolbar.pack(side='right')
        self.tool_btns = {}
        for glyph, tip, cmd in toolbar:
            b = ctk.CTkButton(self.toolbar, text='', image=app.icons.glyph(glyph, 17), width=34, height=32,
                              corner_radius=9, fg_color='transparent', hover_color=th.PANEL3, command=cmd)
            b.pack(side='left', padx=1)
            Tooltip(b, tip)
            self.tool_btns[glyph] = b

        pathrow = ctk.CTkFrame(self, fg_color='transparent')
        pathrow.grid(row=1, column=0, sticky='ew', padx=14, pady=(2, 2))
        pathrow.columnconfigure(0, weight=1)
        self.path_var = tk.StringVar()
        self.path_entry = ctk.CTkEntry(pathrow, textvariable=self.path_var, height=34, corner_radius=10,
                                       font=app.f_mono, fg_color=th.PANEL2, border_color=th.BORDER, border_width=1,
                                       text_color=th.TEXT)
        self.path_entry.grid(row=0, column=0, sticky='ew')
        self.path_entry.bind('<Return>', lambda e: self.on_go(self.path_var.get()))
        self.go_btn = ctk.CTkButton(pathrow, text='Go', width=44, height=34, corner_radius=10, font=app.f_bold,
                                    fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                                    command=lambda: self.on_go(self.path_var.get()))
        self.go_btn.grid(row=0, column=1, padx=(6, 0))
        # quick filter: type part of a name (or a pattern like *.xml) to show only matching rows
        self.filter_var = tk.StringVar()
        # (no textvariable: CustomTkinter hides the placeholder text when one is attached)
        self.filter_entry = ctk.CTkEntry(pathrow, width=120, height=34, corner_radius=10,
                                         font=app.f_small, fg_color=th.PANEL2, border_color=th.BORDER, border_width=1,
                                         text_color=th.TEXT, placeholder_text='Filter…')
        self.filter_entry.grid(row=0, column=2, padx=(6, 0))
        Tooltip(self.filter_entry, 'Show only names containing this text (or matching a pattern like *.xml). '
                                   'Esc clears it.')
        self._all_rows = []
        self._empty_text = 'This folder is empty'
        self._filter_after = None
        self.filter_var.trace_add('write', lambda *a: self._filter_soon())
        self.filter_entry.bind('<KeyRelease>', lambda e: self._filter_typed(), add='+')
        self.filter_entry.bind('<Escape>', lambda e: (self.clear_filter(), self.tree.focus_set(), 'break')[2])

        self.crumbs = ctk.CTkFrame(self, fg_color='transparent', height=26)
        self.crumbs.grid(row=2, column=0, sticky='ew', padx=12, pady=(0, 2))

        ctk.CTkFrame(self, fg_color=th.BORDER, height=1).grid(row=3, column=0, sticky='ew', padx=14, pady=(4, 0))

        wrap = ctk.CTkFrame(self, fg_color='transparent')
        wrap.grid(row=4, column=0, sticky='nsew', padx=(8, 4), pady=(0, 2))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(wrap, style='Mod.Treeview', columns=('size', 'mtime'), selectmode='extended')
        self.tree.heading('#0', text='Name', anchor='w')
        self.tree.heading('size', text='Size', anchor='e')
        self.tree.heading('mtime', text='Modified', anchor='w')
        self.tree.column('#0', width=250, minwidth=150, stretch=True)
        self.tree.column('size', width=84, minwidth=60, stretch=False, anchor='e')
        self.tree.column('mtime', width=128, minwidth=100, stretch=False, anchor='w')
        sb = ctk.CTkScrollbar(wrap, command=self.tree.yview, corner_radius=6, width=12)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky='nsew', pady=6)
        sb.grid(row=0, column=1, sticky='ns', pady=6, padx=(2, 0))
        self.empty_lbl = ctk.CTkLabel(wrap, text='', font=app.f_base, text_color=th.MUTED)
        self.tree.bind('<Double-1>', self._dbl)
        self.tree.bind('<Return>', self._dbl)
        self.tree.bind('<<TreeviewSelect>>', lambda e: self.on_selection and self.on_selection())

        self.footer = ctk.CTkFrame(self, fg_color='transparent')
        self.footer.grid(row=5, column=0, sticky='ew', padx=14, pady=(2, 12))
        self.count_lbl = ctk.CTkLabel(self.footer, text='', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.count_lbl.pack(side='left')
        self.drop_hint = False
        self._drop_key = None
        self._drop_prev = None
        self._hint = ctk.CTkLabel(wrap, text='', font=app.f_bold, fg_color=th.ACCENT, text_color=th.ACCENT_TEXT,
                                  corner_radius=12, height=28)

    def set_path(self, path: str, crumbs: List[Tuple[str, str]]):
        self.path_var.set(path)
        for w in self.crumbs.winfo_children():
            w.destroy()
        if len(crumbs) > 6:
            crumbs = [('…', crumbs[-6][1])] + crumbs[-5:]
        for i, (label, target) in enumerate(crumbs):
            if i:
                ctk.CTkLabel(self.crumbs, text='›', font=self.app.f_small, text_color=th.MUTED,
                             width=10).pack(side='left')
            last = i == len(crumbs) - 1
            b = ctk.CTkButton(self.crumbs, text=label, height=24, width=10, corner_radius=7, font=self.app.f_small,
                              fg_color=th.PANEL3 if last else 'transparent', hover_color=th.PANEL3,
                              text_color=th.ACCENT if last else th.MUTED, border_spacing=3,
                              command=lambda t=target: self.on_go(t))
            b.pack(side='left', padx=1)

    def _filter_typed(self):
        txt = self.filter_entry.get()
        if txt != self.filter_var.get():
            self.filter_var.set(txt)

    def clear_filter(self):
        self.filter_entry.delete(0, 'end')
        self.filter_var.set('')

    def _filter_soon(self):
        if self._filter_after is not None:
            self.after_cancel(self._filter_after)
        self._filter_after = self.after(120, self._apply_filter)

    def _apply_filter(self):
        self._filter_after = None
        self._show_rows(self._all_rows, self._empty_text)

    def _matches(self, name: str) -> bool:
        f = self.filter_var.get().strip().lower()
        if not f:
            return True
        if any(ch in f for ch in '*?['):
            import fnmatch
            return fnmatch.fnmatch(name.lower(), f)
        return f in name.lower()

    def populate(self, rows: List[dict], empty_text: str = 'This folder is empty'):
        """rows: dict(iid, name, icon, size, mtime, is_dir). First row may be the '..' entry."""
        self._all_rows = list(rows)
        self._empty_text = empty_text
        self._show_rows(rows, empty_text)

    def _show_rows(self, rows: List[dict], empty_text: str):
        if self.filter_var.get().strip():
            shown = [r for r in rows if r['iid'] == '..' or self._matches(r['name'])]
            if len(shown) < len(rows) and not [r for r in shown if r['iid'] != '..']:
                empty_text = f"Nothing matches “{self.filter_var.get().strip()}”"
            rows = shown
        self.clear_drop()
        self.tree.delete(*self.tree.get_children())
        self.row_meta = {r['iid']: r for r in rows}
        self.rows_order = [r['iid'] for r in rows]
        for i, r in enumerate(rows):
            self.tree.insert('', 'end', iid=r['iid'], text='  ' + r['name'], image=self.app.icons.tree(r['icon']),
                             values=(r.get('size', ''), r.get('mtime', '')),
                             tags=('odd' if i % 2 else 'even',) + (('dir',) if r.get('is_dir') else ()))
        hook = getattr(self.app, '_refresh_compare', None)
        if hook is not None:
            try:
                hook()
            except Exception:
                pass
        real = [r for r in rows if r['iid'] != '..']
        if not real:
            self.empty_lbl.place(relx=0.5, rely=0.55, anchor='center')
            self.empty_lbl.configure(text=empty_text)
            self.empty_lbl.lift()
        else:
            self.empty_lbl.place_forget()

    def selected(self) -> List[str]:
        return [i for i in self.tree.selection() if i != '..']

    def select_all(self):
        """Ctrl+A: everything shown in this folder (not the '..' row)."""
        rows = [i for i in self.tree.get_children() if i != '..']
        self.tree.selection_set(rows)
        if rows:
            self.tree.focus(rows[0])
        self.tree.focus_set()

    def _dbl(self, event=None):
        sel = self.tree.selection()
        if event is not None and getattr(event, 'type', None) is not None and str(event.type) in ('4', 'ButtonPress'):
            row = self.tree.identify_row(event.y)
            if not row:
                return
            sel = (row,)
        if sel:
            self.on_open(sel[0])

    def set_drop_highlight(self, on: bool):
        self.configure(border_color=th.ACCENT if on else th.BORDER, border_width=2 if on else 1)

    def set_drop_target(self, row: Optional[str], hint: str = '', whole: bool = False):
        """Show where a drag would land.
        row   - iid of the FOLDER row that will receive the items (gets the accent highlight)
        whole - True when the drop goes into the folder this pane is showing (pane outline)
        hint  - the small 'Drop into <folder>' label"""
        key = (row, whole, hint)
        if key == self._drop_key:
            return
        self._restore_drop_row()
        self._drop_key = key
        if row and self.tree.exists(row):
            tags = list(self.tree.item(row, 'tags'))
            was_sel = row in self.tree.selection()
            self._drop_prev = (row, tags, was_sel)
            if was_sel:
                self.tree.selection_remove(row)
            self.tree.item(row, tags=['drop'] + [t for t in tags if t not in ('dir',)])
            self.tree.see(row)
        self.set_drop_highlight(whole)
        if hint:
            self._hint.configure(text=f'  ↓  Drop into  {hint}  ')
            self._hint.place(relx=0.5, rely=1.0, anchor='s', y=-12)
            self._hint.lift()
        else:
            self._hint.place_forget()

    def _restore_drop_row(self):
        if self._drop_prev:
            row, tags, was_sel = self._drop_prev
            self._drop_prev = None
            if self.tree.exists(row):
                self.tree.item(row, tags=tags)
                if was_sel:
                    self.tree.selection_add(row)

    def clear_drop(self):
        self._restore_drop_row()
        self._drop_key = None
        self.set_drop_highlight(False)
        self._hint.place_forget()


def apply_tree_style(app, mode: str):
    c = th.TREE[mode]
    st = ttk.Style(app)
    st.theme_use('clam')
    sc = app.dpi_scale
    st.layout('Mod.Treeview.Item', [('Treeitem.padding', {'sticky': 'nswe', 'children': [
        ('Treeitem.image', {'side': 'left', 'sticky': ''}), ('Treeitem.text', {'side': 'left', 'sticky': ''})]})])
    st.configure('Mod.Treeview', background=c['bg'], fieldbackground=c['bg'], foreground=c['fg'], borderwidth=0,
                 relief='flat', rowheight=int(32 * sc), font=app.tk_font, indent=0, lightcolor=c['bg'],
                 darkcolor=c['bg'], bordercolor=c['bg'], focuscolor=c['bg'])
    st.map('Mod.Treeview', background=[('selected', c['sel'])], foreground=[('selected', c['sel_fg'])])
    st.configure('Mod.Treeview.Heading', background=c['head'], foreground=c['head_fg'], font=app.tk_font_small,
                 relief='flat', borderwidth=0, padding=(8, 6), lightcolor=c['head'], darkcolor=c['head'],
                 bordercolor=c['head'])
    st.map('Mod.Treeview.Heading', background=[('active', c['head'])], foreground=[('active', c['fg'])])
    dark = mode == 'dark'
    for pane in getattr(app, 'panes', []):
        # Tk gives the tag that was CREATED FIRST the final say, so the highlights are set up
        # before the zebra stripes: drop target > hover > compare colours > stripes
        pane.tree.tag_configure('drop', background=c['drop'], foreground=c['drop_fg'])
        pane.tree.tag_configure('hover', background='#1d2420' if dark else '#eaf0ea')
        # directory compare (FileZilla colours): only on this side / size differs / newer here
        pane.tree.tag_configure('cmp_only', background='#3b3512' if dark else '#fff3bf')
        pane.tree.tag_configure('cmp_diff', background='#45201f' if dark else '#ffdcdc')
        pane.tree.tag_configure('cmp_newer', background='#173d22' if dark else '#d3f9d8')
        pane.tree.tag_configure('odd', background=c['alt'])
        pane.tree.tag_configure('even', background=c['bg'])
        pane.tree.tag_configure('dir', foreground=c['fg'])


class Segmented(ctk.CTkFrame):
    """Pill-style segmented control (selected = accent, others readable in both themes)."""
    def __init__(self, master, app, values: Sequence[str], variable: Optional[tk.StringVar] = None,
                 command: Optional[Callable[[str], None]] = None, height: int = 34, font=None, width: int = 0):
        super().__init__(master, fg_color=th.PANEL2, corner_radius=height // 2 + 1, height=height + 6)
        self.app, self.values, self.command = app, list(values), command
        self.var = variable or tk.StringVar(value=self.values[0])
        self.btns = {}
        for v in self.values:
            b = ctk.CTkButton(self, text=v, height=height - 4, width=width or 70, corner_radius=(height - 4) // 2,
                              font=font or app.f_bold, border_spacing=2, command=lambda v=v: self.select(v))
            b.pack(side='left', padx=3, pady=3)
            self.btns[v] = b
        self.var.trace_add('write', lambda *a: self._paint())
        self._paint()

    def select(self, v: str):
        self.var.set(v)
        if self.command:
            self.command(v)

    def set(self, v: str):
        self.var.set(v)

    def _paint(self):
        cur = self.var.get()
        for v, b in self.btns.items():
            if v == cur:
                b.configure(fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT)
            else:
                b.configure(fg_color='transparent', hover_color=th.PANEL3, text_color=th.MUTED)
