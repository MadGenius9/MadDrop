"""MadDrop - the bigger windows: Site manager, Sync preview, File preview, Editing list, master password."""
from __future__ import annotations

import io
import os
import posixpath
import tkinter as tk
from tkinter import filedialog, ttk
from typing import Dict, List, Optional

import customtkinter as ctk
from PIL import Image

import mod_core as core
import mod_sites
import mod_sync as sy
import mod_tools as mt
import moddrop_theme as th
from moddrop_widgets import Dialog, Segmented, Tooltip, choose, prompt


class BigDialog(ctk.CTkToplevel):
    """Resizable window for the large dialogs. modal=False keeps the main window usable (preview)."""

    def __init__(self, app, title: str, width: int, height: int, modal: bool = True, minsize=(640, 420)):
        super().__init__(app)
        self.app = app
        self.result = None
        self.title(title)
        th.apply_icon(self)
        self.configure(fg_color=th.PANEL)
        self.minsize(*minsize)
        if modal:
            self.transient(app)
        self._modal = modal
        w = min(width, max(minsize[0], app.winfo_width() - 40))
        h = min(height, max(minsize[1], app.winfo_height() - 40))
        x = app.winfo_rootx() + max(0, (app.winfo_width() - w) // 2)
        y = app.winfo_rooty() + max(0, (app.winfo_height() - h) // 3)
        self.geometry(f'{w}x{h}+{x}+{y}')
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda e: self.close())
        if modal:
            self.after(120, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except tk.TclError:
            pass

    def close(self):
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


def accent_btn(master, app, text, cmd, width=0, **kw):
    return ctk.CTkButton(master, text=text, height=36, corner_radius=10, font=app.f_bold, fg_color=th.ACCENT,
                         hover_color=th.ACCENT_HOVER, text_color=th.ACCENT_TEXT, command=cmd,
                         **({'width': width} if width else {}), **kw)


def plain_btn(master, app, text, cmd, width=0, **kw):
    return ctk.CTkButton(master, text=text, height=36, corner_radius=10, font=app.f_bold, fg_color=th.PANEL3,
                         hover_color=th.BORDER, text_color=th.TEXT, command=cmd,
                         **({'width': width} if width else {}), **kw)


def label(master, app, text, tiny=True):
    return ctk.CTkLabel(master, text=text, font=app.f_tiny if tiny else app.f_small, text_color=th.MUTED, anchor='w')


def entry(master, app, var=None, **kw):
    kw.setdefault('font', app.f_base)
    return ctk.CTkEntry(master, textvariable=var, height=34, corner_radius=9, fg_color=th.PANEL2,
                        border_color=th.BORDER, **kw)


# --------------------------------------------------------------------------- master password
def master_dialog(app, mode: str) -> Optional[str]:
    """mode 'create' (twice) or 'unlock'. Returns the password or None."""
    d = Dialog(app, 'Master password', 460)
    body = ctk.CTkFrame(d, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
    ctk.CTkLabel(body, text='Protect saved passwords' if mode == 'create' else 'Unlock saved passwords',
                 font=app.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')
    txt = ('Saved passwords are encrypted with a master password you choose now (scrypt + AES). '
           'You type it once per session. If you forget it, saved passwords cannot be recovered - '
           'you would just enter them again.'
           if mode == 'create' else
           'Enter your master password to use the saved passwords.')
    ctk.CTkLabel(body, text=txt, font=app.f_small, text_color=th.MUTED, justify='left', anchor='w',
                 wraplength=410).pack(fill='x', pady=(8, 10))
    v1, v2 = tk.StringVar(), tk.StringVar()
    e1 = ctk.CTkEntry(body, textvariable=v1, show='•', height=38, corner_radius=10, font=app.f_base,
                      fg_color=th.PANEL2, border_color=th.BORDER, placeholder_text='Master password')
    e1.pack(fill='x')
    e2 = None
    if mode == 'create':
        e2 = ctk.CTkEntry(body, textvariable=v2, show='•', height=38, corner_radius=10, font=app.f_base,
                          fg_color=th.PANEL2, border_color=th.BORDER, placeholder_text='Repeat it')
        e2.pack(fill='x', pady=(8, 0))
    msg = ctk.CTkLabel(body, text='', font=app.f_small, text_color=th.DANGER, anchor='w')
    msg.pack(fill='x', pady=(6, 0))
    row = ctk.CTkFrame(d, fg_color='transparent')
    row.pack(fill='x', padx=22, pady=(10, 20))

    def ok():
        if not v1.get():
            msg.configure(text='Type a password.')
            return
        if mode == 'create' and v1.get() != v2.get():
            msg.configure(text='The two passwords are different.')
            return
        d.result = v1.get()
        d.destroy()
    accent_btn(row, app, 'Save' if mode == 'create' else 'Unlock', ok).pack(side='right', padx=(8, 0))
    plain_btn(row, app, 'Not now', d.destroy).pack(side='right')
    for e in (e1, e2):
        if e is not None:
            e.bind('<Return>', lambda ev: ok())
    d.after(150, e1.focus_set)
    return d.run()


# ------------------------------------------------------------------------------ site manager
PROTOS = ['SFTP', 'FTP', 'FTPS']


class SiteManagerDialog(BigDialog):
    def __init__(self, app):
        super().__init__(app, 'Site manager', 900, 700, minsize=(820, 560))
        self.app = app
        self.store = app.store
        self.sel = None
        self.sel_folder = ''
        self.iid_map = {}
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        left = ctk.CTkFrame(self, fg_color=th.PANEL2, corner_radius=0, width=290)
        left.grid(row=0, column=0, sticky='nsew')
        left.grid_propagate(False)
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)
        top = ctk.CTkFrame(left, fg_color='transparent')
        top.grid(row=0, column=0, sticky='ew', padx=12, pady=(14, 6))
        ctk.CTkLabel(top, text='Sites', font=app.f_title, text_color=th.TEXT).pack(side='left')
        for glyph, tip, cmd in (('newfolder', 'New folder', self.new_folder), ('plus', 'New site', self.new_site)):
            b = ctk.CTkButton(top, text='', image=app.icons.glyph(glyph, 17), width=34, height=32, corner_radius=9,
                              fg_color='transparent', hover_color=th.PANEL3, command=cmd)
            b.pack(side='right', padx=1)
            Tooltip(b, tip)
        wrap = ctk.CTkFrame(left, fg_color='transparent')
        wrap.grid(row=1, column=0, sticky='nsew', padx=(8, 2), pady=(0, 4))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(wrap, style='Mod.Treeview', show='tree', selectmode='browse')
        sb = ctk.CTkScrollbar(wrap, command=self.tree.yview, corner_radius=6, width=12)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        sb.grid(row=0, column=1, sticky='ns', padx=(2, 0))
        self.tree.bind('<<TreeviewSelect>>', lambda e: self.on_select())
        self.tree.bind('<Double-1>', lambda e: self.connect())
        self.tree.bind('<Delete>', lambda e: self.delete())
        foot = ctk.CTkFrame(left, fg_color='transparent')
        foot.grid(row=2, column=0, sticky='ew', padx=12, pady=(4, 14))
        self.import_btn = plain_btn(foot, app, 'Import from FileZilla…', self.import_filezilla)
        self.import_btn.pack(fill='x')
        Tooltip(self.import_btn, "Pick FileZilla's sitemanager.xml (folder: %APPDATA%\\FileZilla). "
                                 'Hosts, users, folders and passwords come across.')
        self.import_md_btn = plain_btn(foot, app, 'Import from MadDrop…', self.import_maddrop)
        self.import_md_btn.pack(fill='x', pady=(6, 0))
        Tooltip(self.import_md_btn, 'Pick mod_uploader_profiles.json from an older MadDrop / ModDrop folder or a '
                                    'backup. Sites, saved passwords, bookmarks and backup jobs come across; '
                                    'nothing you already have is changed.')

        right = ctk.CTkFrame(self, fg_color='transparent')
        right.grid(row=0, column=1, sticky='nsew', padx=22, pady=(16, 14))
        right.columnconfigure((0, 1), weight=1, uniform='f')
        right.rowconfigure(12, weight=1)
        self.title_lbl = ctk.CTkLabel(right, text='', font=app.f_title, text_color=th.TEXT, anchor='w')
        self.title_lbl.grid(row=0, column=0, columnspan=2, sticky='ew')
        self.v_name, self.v_folder, self.v_proto = tk.StringVar(), tk.StringVar(), tk.StringVar(value='SFTP')
        self.v_host, self.v_port, self.v_user, self.v_pass = (tk.StringVar(), tk.StringVar(value='22'),
                                                              tk.StringVar(), tk.StringVar())
        self.v_local, self.v_remote = tk.StringVar(), tk.StringVar()
        self.v_remember = tk.BooleanVar(value=True)

        def field(row, col, text, var, span=1, show='', ph=''):
            f = ctk.CTkFrame(right, fg_color='transparent')
            f.grid(row=row, column=col, columnspan=span, sticky='ew', padx=(0, 8) if col == 0 and span == 1 else 0,
                   pady=(8, 0))
            label(f, app, text).pack(fill='x')
            e = ctk.CTkEntry(f, textvariable=var, height=36, corner_radius=9, font=app.f_base, show=show,
                             fg_color=th.PANEL2, border_color=th.BORDER, placeholder_text=ph)
            e.pack(fill='x', pady=(2, 0))
            return e
        self.e_name = field(1, 0, 'NAME', self.v_name, ph='My server')
        field(1, 1, 'FOLDER', self.v_folder, ph='Games/7 Days to Die')
        pf = ctk.CTkFrame(right, fg_color='transparent')
        pf.grid(row=2, column=0, sticky='w', pady=(8, 0))
        label(pf, app, 'PROTOCOL').pack(fill='x')
        self.seg = Segmented(pf, app, PROTOS, variable=self.v_proto, height=34, width=78, command=self._proto)
        self.seg.pack(anchor='w', pady=(2, 0))
        hp = ctk.CTkFrame(right, fg_color='transparent')
        hp.grid(row=3, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        hp.columnconfigure(0, weight=1)
        label(hp, app, 'HOST').grid(row=0, column=0, sticky='w')
        label(hp, app, 'PORT').grid(row=0, column=1, sticky='w', padx=(8, 0))
        ctk.CTkEntry(hp, textvariable=self.v_host, height=36, corner_radius=9, font=app.f_mono, fg_color=th.PANEL2,
                     border_color=th.BORDER).grid(row=1, column=0, sticky='ew')
        ctk.CTkEntry(hp, textvariable=self.v_port, width=90, height=36, corner_radius=9, font=app.f_mono,
                     fg_color=th.PANEL2, border_color=th.BORDER).grid(row=1, column=1, padx=(8, 0))
        field(4, 0, 'USERNAME', self.v_user)
        self.e_pass = field(4, 1, 'PASSWORD', self.v_pass, show='•')
        self.rem = ctk.CTkCheckBox(right, text='Remember password (encrypted)', variable=self.v_remember,
                                   font=app.f_small, fg_color=th.ACCENT, hover_color=th.ACCENT_HOVER,
                                   text_color=th.TEXT, checkmark_color=th.ACCENT_TEXT, checkbox_width=18,
                                   checkbox_height=18, corner_radius=5)
        self.rem.grid(row=5, column=0, columnspan=2, sticky='w', pady=(8, 0))
        self.pw_note = ctk.CTkLabel(right, text='', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.pw_note.grid(row=6, column=0, columnspan=2, sticky='ew')
        field(7, 0, 'DEFAULT PC FOLDER', self.v_local, ph='C:\\Users\\you\\Downloads')
        field(7, 1, 'DEFAULT SERVER FOLDER', self.v_remote, ph='/Mods')
        label(right, app, 'NOTES').grid(row=8, column=0, columnspan=2, sticky='w', pady=(10, 2))
        self.notes = ctk.CTkTextbox(right, height=70, fg_color=th.PANEL2, text_color=th.TEXT, font=app.f_base,
                                    corner_radius=9, border_width=1, border_color=th.BORDER)
        self.notes.grid(row=9, column=0, columnspan=2, sticky='nsew')
        right.rowconfigure(9, weight=1)
        self.msg = ctk.CTkLabel(right, text='', font=app.f_small, text_color=th.MUTED, anchor='w', justify='left',
                                wraplength=520)
        self.msg.grid(row=10, column=0, columnspan=2, sticky='ew', pady=(6, 0))
        btns = ctk.CTkFrame(right, fg_color='transparent')
        btns.grid(row=11, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        self.del_btn = ctk.CTkButton(btns, text='Delete', height=36, width=80, corner_radius=10, font=app.f_bold,
                                     fg_color='transparent', border_width=1, border_color=th.DANGER,
                                     text_color=th.DANGER, hover_color=th.PANEL3, command=self.delete)
        self.del_btn.pack(side='left')
        self.connect_btn = accent_btn(btns, app, 'Connect', self.connect, 120)
        self.connect_btn.pack(side='right')
        self.save_btn = plain_btn(btns, app, 'Save', self.save, 90)
        self.save_btn.pack(side='right', padx=(0, 8))
        self.refresh()
        first = self.store.names()
        if first:
            self.select_site(self.store.data.get('last_profile')
                             if self.store.data.get('last_profile') in first else first[0])
        else:
            self.new_site()

    # -- tree --------------------------------------------------------------------------------
    def refresh(self, keep: Optional[str] = None):
        self.tree.delete(*self.tree.get_children())
        self.iid_map.clear()

        def add(parent: str, node: dict, path: str):
            for fname in sorted(node['folders'], key=str.lower):
                p = f'{path}/{fname}' if path else fname
                iid = self.tree.insert(parent, 'end', text='  ' + fname, image=self.app.icons.tree('folder'), open=True)
                self.iid_map[iid] = ('folder', p)
                add(iid, node['folders'][fname], p)
            for s in node['sites']:
                iid = self.tree.insert(parent, 'end', text='  ' + s, image=self.app.icons.tree('drive'))
                self.iid_map[iid] = ('site', s)
        add('', self.store.tree(), '')
        if keep:
            for iid, (k, n) in self.iid_map.items():
                if k == 'site' and n == keep:
                    self.tree.selection_set(iid)
                    self.tree.see(iid)

    def _iid_of(self, name):
        for iid, (k, n) in self.iid_map.items():
            if k == 'site' and n == name:
                return iid
        return None

    def on_select(self):
        sel = self.tree.selection()
        if not sel:
            return
        kind, name = self.iid_map.get(sel[0], (None, None))
        if kind == 'site':
            self.select_site(name, from_tree=True)
        elif kind == 'folder':
            self.sel_folder = name

    def select_site(self, name: str, from_tree: bool = False):
        prof = self.store.get(name)
        if not prof:
            return
        self.sel = name
        self.title_lbl.configure(text=name)
        self.v_name.set(name)
        self.v_folder.set(prof.get('folder', ''))
        self.v_proto.set(prof.get('protocol', 'SFTP'))
        self.v_host.set(prof.get('host', ''))
        self.v_port.set(str(prof.get('port', core.DEFAULT_PORTS.get(prof.get('protocol', 'SFTP'), 22))))
        self.v_user.set(prof.get('username', ''))
        self.v_pass.set('')
        self.v_local.set(prof.get('local_dir', ''))
        self.v_remote.set(prof.get('remote_dir', ''))
        self.notes.delete('1.0', 'end')
        self.notes.insert('1.0', prof.get('notes', ''))
        has = self.store.has_password(name)
        self.v_remember.set(True)
        self.pw_note.configure(text='A password is saved (encrypted). Leave this empty to keep it, or type a new one.'
                               if has else 'No password saved for this site.')
        # an import result stays visible through the selection it causes (the tree's select
        # event comes back here a moment later)
        keep = getattr(self, '_keep_msg', None)
        self.msg.configure(text=keep[0], text_color=keep[1]) if keep else self.msg.configure(text='')
        if not from_tree:
            iid = self._iid_of(name)
            if iid:
                self.tree.selection_set(iid)

    def new_site(self):
        self.sel = None
        self.tree.selection_remove(*self.tree.selection())
        self.title_lbl.configure(text='New site')
        self.v_name.set('')
        self.v_folder.set(self.sel_folder)
        self.v_proto.set('SFTP')
        self.v_host.set('')
        self.v_port.set('22')
        self.v_user.set('')
        self.v_pass.set('')
        self.v_local.set('')
        self.v_remote.set('')
        self.notes.delete('1.0', 'end')
        self.pw_note.configure(text='')
        self.msg.configure(text='')
        self.after(100, self.e_name.focus_set)

    def new_folder(self):
        name = self.app.prompt('New folder', 'Name (use / for sub-folders, e.g. Games/7DTD):', '', 'Create')
        if name and name.strip('/ '):
            self.store.add_folder(name.strip('/ '))
            self.refresh(self.sel)

    def _proto(self, v):
        try:
            cur = int(self.v_port.get())
        except ValueError:
            cur = None
        if cur in core.DEFAULT_PORTS.values() or cur is None:
            self.v_port.set(str(core.DEFAULT_PORTS[v]))

    def _read(self) -> Optional[tuple]:
        name = self.v_name.get().strip()
        host = self.v_host.get().strip()
        if not name or not host:
            self.msg.configure(text='Give the site a name and a host.', text_color=th.DANGER)
            return None
        host, port, proto = core.parse_host_input(host)
        try:
            p = int(self.v_port.get())
            if not 0 < p < 65536:
                raise ValueError
        except ValueError:
            self.msg.configure(text='The port must be a number such as 21, 22 or 8821.', text_color=th.DANGER)
            return None
        if port and proto:
            p = port
        prof = {'protocol': proto or self.v_proto.get(), 'host': host, 'port': p,
                'username': self.v_user.get().strip(), 'folder': self.v_folder.get().strip('/ '),
                'notes': self.notes.get('1.0', 'end').strip(), 'local_dir': self.v_local.get().strip(),
                'remote_dir': self.v_remote.get().strip(), 'preset': 'Custom'}
        old = self.store.get(self.sel) if self.sel else {}
        if old.get('preset') in core.PRESETS and self.sel == name:
            prof['preset'] = old['preset']
        if old.get('key_file'):
            prof['key_file'] = old['key_file']   # set from the Connect window; keep it when editing here
        return name, prof

    def save(self, quiet: bool = False) -> Optional[str]:
        got = self._read()
        if not got:
            return None
        name, prof = got
        pw = self.v_pass.get()
        try:
            if pw and self.v_remember.get():
                if not self.app.ensure_vault(create=True):
                    self.msg.configure(text='Password not saved (no master password). The site was saved without it.',
                                       text_color=th.RUST)
                    pw = ''
                    self.store.put_site(name, prof, keep_password=self.v_remember.get())
                else:
                    self.store.put_site(name, prof, password=pw)
            else:
                self.store.put_site(name, prof, keep_password=self.v_remember.get())
                if not self.v_remember.get():
                    self.store.forget_password(name)
        except mod_sites.VaultError as e:
            self.msg.configure(text=str(e), text_color=th.DANGER)
            return None
        except OSError as e:
            self.msg.configure(text=f'Could not save: {e}', text_color=th.DANGER)
            return None
        if self.sel and self.sel != name and self.sel in self.store.data['profiles']:
            self.store.delete(self.sel)
        self.sel = name
        self.app._refresh_profiles()
        self.refresh(name)
        self.title_lbl.configure(text=name)
        if not quiet:
            self.msg.configure(text='Saved.', text_color=th.OK)
        self.pw_note.configure(text='A password is saved (encrypted). Leave this empty to keep it, or type a new one.'
                               if self.store.has_password(name) else 'No password saved for this site.')
        return name

    def delete(self):
        sel = self.tree.selection()
        if not sel:
            return
        kind, name = self.iid_map.get(sel[0], (None, None))
        if kind == 'site':
            if self.app.choose('Delete site?', f'Remove “{name}” and its saved password from this PC?',
                               [('Cancel', False, 'plain'), ('Delete', True, 'danger')], icon='danger'):
                self.store.delete(name)
                self.sel = None
        elif kind == 'folder':
            if self.app.choose('Delete folder?', f'Remove the folder “{name}”? Its sites move up one level.',
                               [('Cancel', False, 'plain'), ('Delete folder', True, 'danger')], icon='warn'):
                self.store.delete_folder(name)
        else:
            return
        self.app._refresh_profiles()
        self.refresh()
        names = self.store.names()
        if names:
            self.select_site(names[0])
        else:
            self.new_site()

    def connect(self):
        name = self.save(quiet=True)
        if not name:
            return
        pw = self.v_pass.get() or None
        self.close()
        self.app.connect_site(name, password=pw, new_tab=getattr(self, 'new_tab', False))

    def import_filezilla(self):
        path = filedialog.askopenfilename(
            parent=self, title="Choose FileZilla's sitemanager.xml",
            initialdir=os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), 'FileZilla')
            if os.path.isdir(os.path.join(os.environ.get('APPDATA', ''), 'FileZilla')) else os.path.expanduser('~'),
            filetypes=[('FileZilla sites', 'sitemanager.xml *.xml'), ('All files', '*.*')])
        if not path:
            return
        self.import_from(path)

    def import_maddrop(self):
        start = os.path.join(os.path.expanduser('~'), 'Downloads')
        path = filedialog.askopenfilename(
            parent=self, title='Choose mod_uploader_profiles.json from an older MadDrop',
            initialdir=start if os.path.isdir(start) else os.path.expanduser('~'),
            filetypes=[('MadDrop sites', 'mod_uploader_profiles.json *.json'), ('All files', '*.*')])
        if not path:
            return None
        return self.import_maddrop_from(path)

    def import_maddrop_from(self, path: str):
        try:
            if self.store.vault.uses_master and not self.store.vault.unlocked:
                self.app.ensure_vault(create=True)
            res = self.store.import_maddrop(path)
        except Exception as e:
            self.msg.configure(text=f'Could not read that file: {e}', text_color=th.DANGER)
            return None
        self.app._refresh_profiles()
        self.refresh(res.added[0] if res.added else None)
        notes = [x for x in res.skipped if not x.endswith('already here')]
        here = len(res.skipped) - len(notes)
        text = f'Imported {len(res.added)} site(s).'
        if here:
            text += f' {here} were already here.'
        if notes:
            text += ' ' + '; '.join(notes[:3])
        self._keep_msg = (text, th.OK if res.added else th.RUST)
        self.msg.configure(text=text, text_color=self._keep_msg[1])
        if res.added and res.added[0] in self.store.data['profiles']:
            self.select_site(res.added[0])
        self.after(1500, lambda: setattr(self, '_keep_msg', None))
        return res

    def import_from(self, path: str):
        try:
            if self.store.vault.uses_master and not self.store.vault.unlocked:
                self.app.ensure_vault(create=True)
            res = self.store.import_filezilla(path)
        except Exception as e:
            self.msg.configure(text=f'Could not read that file: {e}', text_color=th.DANGER)
            return None
        self.app._refresh_profiles()
        self.refresh(res.added[0] if res.added else None)
        extra = f' {len(res.skipped)} not imported: ' + '; '.join(res.skipped[:3]) if res.skipped else ''
        self._keep_msg = (f'Imported {len(res.added)} site(s) into the folder “FileZilla import”.{extra}',
                          th.OK if res.added else th.RUST)
        self.msg.configure(text=self._keep_msg[0], text_color=self._keep_msg[1])
        if res.added:
            self.select_site(res.added[0])
        self.after(1500, lambda: setattr(self, '_keep_msg', None))
        return res


# ---------------------------------------------------------------------------------- sync
KIND_TAG = {'new': 'k_new', 'changed': 'k_changed', 'delete': 'k_delete', 'conflict': 'k_conflict'}


class SyncDialog(BigDialog):
    def __init__(self, app):
        super().__init__(app, 'Sync folders', 1000, 640, minsize=(860, 520))
        self.app = app
        self.sess = app.sess
        self.items = []
        self.busy = False
        self.cancel = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        head = ctk.CTkFrame(self, fg_color='transparent')
        head.grid(row=0, column=0, sticky='ew', padx=22, pady=(18, 4))
        head.columnconfigure((0, 1), weight=1, uniform='p')
        ctk.CTkLabel(head, text='Sync folders', font=app.f_title, text_color=th.TEXT,
                     anchor='w').grid(row=0, column=0, columnspan=2, sticky='w')
        self.v_local = tk.StringVar(value=app.local_path)
        self.v_remote = tk.StringVar(value=app.remote_path)
        for col, (text, var, browse) in enumerate((('PC FOLDER', self.v_local, True),
                                                   ('SERVER FOLDER', self.v_remote, False))):
            f = ctk.CTkFrame(head, fg_color='transparent')
            f.grid(row=1, column=col, sticky='ew', padx=(0, 10) if col == 0 else (10, 0), pady=(8, 0))
            f.columnconfigure(0, weight=1)
            label(f, app, text).grid(row=0, column=0, sticky='w')
            entry(f, app, var, font=app.f_mono).grid(row=1, column=0, sticky='ew')
            if browse:
                plain_btn(f, app, 'Browse…', self._browse, 90).grid(row=1, column=1, padx=(6, 0))
        opts = ctk.CTkFrame(self, fg_color='transparent')
        opts.grid(row=1, column=0, sticky='ew', padx=22, pady=(10, 6))
        self.v_dir = tk.StringVar(value='Upload  →')
        self.seg = Segmented(opts, app, ['Upload  →', '←  Download', '⇄  Mirror'], variable=self.v_dir, height=34,
                             width=118, command=lambda v: self._dir_changed())
        self.seg.pack(side='left')
        self.v_del = tk.BooleanVar(value=bool(app.v_delete.get()))
        self.del_sw = ctk.CTkSwitch(opts, text='Delete extras on the target', variable=self.v_del, font=app.f_small,
                                    progress_color=th.RUST, text_color=th.TEXT, command=self._del_changed)
        self.del_sw.pack(side='left', padx=(18, 0))
        self.cmp_btn = accent_btn(opts, app, 'Compare', self.compare, 110)
        self.cmp_btn.pack(side='right')
        self.dir_help = ctk.CTkLabel(opts, text='', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.dir_help.pack(side='left', padx=(18, 0))
        self._dir_changed()

        mid = ctk.CTkFrame(self, fg_color='transparent')
        mid.grid(row=2, column=0, sticky='nsew', padx=(18, 12), pady=(2, 4))
        mid.rowconfigure(0, weight=1)
        mid.columnconfigure(0, weight=1)
        cols = ('change', 'size', 'when', 'note')
        self.tree = ttk.Treeview(mid, style='Mod.Treeview', columns=cols, selectmode='extended')
        self.tree.heading('#0', text='  ☑  Path', anchor='w', command=self.toggle_all)
        self.tree.heading('change', text='Change', anchor='w')
        self.tree.heading('size', text='Size', anchor='e')
        self.tree.heading('when', text='Date (source → target)', anchor='w')
        self.tree.heading('note', text='Note', anchor='w')
        self.tree.column('#0', width=380, stretch=True)
        self.tree.column('change', width=130, stretch=False)
        self.tree.column('size', width=90, stretch=False, anchor='e')
        self.tree.column('when', width=230, stretch=False)
        self.tree.column('note', width=190, stretch=True)
        sb = ctk.CTkScrollbar(mid, command=self.tree.yview, corner_radius=6, width=12)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        sb.grid(row=0, column=1, sticky='ns', padx=(2, 0))
        self.tree.tag_configure('k_new', foreground='#a3e635' if app.mode == 'dark' else '#3f6610')
        self.tree.tag_configure('k_changed', foreground='#7dd3fc' if app.mode == 'dark' else '#0369a1')
        self.tree.tag_configure('k_delete', foreground='#f87171' if app.mode == 'dark' else '#b91c1c')
        self.tree.tag_configure('k_conflict', foreground='#fbbf24' if app.mode == 'dark' else '#b45309')
        self.tree.bind('<Button-1>', self._click)
        self.tree.bind('<space>', self._space)
        self.hint = ctk.CTkLabel(mid, text='Pick a PC folder and a server folder, then press Compare.\n'
                                           'Nothing changes until you press Synchronize.',
                                 font=app.f_base, text_color=th.MUTED, justify='center')
        self.hint.place(relx=0.5, rely=0.5, anchor='center')

        foot = ctk.CTkFrame(self, fg_color='transparent')
        foot.grid(row=3, column=0, sticky='ew', padx=22, pady=(4, 16))
        self.summary = ctk.CTkLabel(foot, text='', font=app.f_base, text_color=th.TEXT, anchor='w')
        self.summary.pack(side='left')
        self.run_btn = accent_btn(foot, app, 'Synchronize', self.run, 150, state='disabled')
        self.run_btn.pack(side='right')
        plain_btn(foot, app, 'Close', self.close, 80).pack(side='right', padx=(0, 8))
        plain_btn(foot, app, 'Select none', lambda: self.set_all(False), 100).pack(side='right', padx=(0, 8))
        plain_btn(foot, app, 'Select all', lambda: self.set_all(True), 90).pack(side='right', padx=(0, 8))

    @property
    def direction(self) -> str:
        v = self.v_dir.get()
        return 'up' if v.startswith('Upload') else 'down' if 'Download' in v else 'mirror'

    def _dir_changed(self):
        self.dir_help.configure(text={'up': 'PC → server', 'down': 'Server → PC',
                                      'mirror': 'Two-way, newer copy wins'}[self.direction])
        self.del_sw.configure(state='disabled' if self.direction == 'mirror' else 'normal')
        if self.items and not self.busy:
            self.items = []
            self._fill()
            self.summary.configure(text='Direction changed - press Compare again.')

    def _del_changed(self):
        for i in self.items:
            if i.kind == 'delete':
                i.checked = bool(self.v_del.get())
        self._fill()

    def _browse(self):
        d = filedialog.askdirectory(parent=self, initialdir=self.v_local.get() or None, title='PC folder to sync')
        if d:
            self.v_local.set(d)

    def compare(self):
        if self.busy:
            if self.cancel is not None:
                self.cancel.set()
            return
        local = self.v_local.get().strip()
        remote = self.v_remote.get().strip() or '/'
        if not local or not os.path.isdir(local):
            self.summary.configure(text='Pick a PC folder that exists.', text_color=th.DANGER)
            return
        s = self.sess.conn
        if s is None or not self.sess.connected:
            self.summary.configure(text='Connect to the server first.', text_color=th.DANGER)
            return
        import threading
        self.cancel = threading.Event()
        self.busy = True
        self.cmp_btn.configure(text='Stop')
        self.run_btn.configure(state='disabled')
        self.hint.place_forget()
        self.summary.configure(text='Reading both folders …', text_color=th.MUTED)
        direction, dele, junk = self.direction, bool(self.v_del.get()), bool(self.app.v_junk.get())
        cancel = self.cancel
        app = self.app
        w = int(app.v_workers.get())

        def work():
            r = None
            try:
                r = core.PooledRemote(s)
                r.connect()

                def prog(side, folders, files, cur):
                    app.post(lambda: self._progress(side, folders, files, cur), self.sess)
                items = sy.preview(local, r, remote, direction, junk, dele, cancel, prog,
                                   lambda: core.PooledRemote(s), w)
                app.post(lambda: self._compared(items), self.sess)
            except core.CancelledError:
                app.post(lambda: self._compare_failed('Stopped.'), self.sess)
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                app.post(lambda: self._compare_failed(msg), self.sess)
            finally:
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass
        app.spawn(work).start()

    def _alive(self) -> bool:
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _progress(self, side, folders, files, cur):
        if self._alive() and self.busy:
            self.summary.configure(text=f'Reading {side}: {folders} folders, {files} files …', text_color=th.MUTED)

    def _compare_failed(self, msg):
        if not self._alive():
            return
        self.busy = False
        self.cmp_btn.configure(text='Compare')
        self.summary.configure(text=msg, text_color=th.DANGER if msg != 'Stopped.' else th.MUTED)

    def _compared(self, items):
        if not self._alive():
            return
        self.busy = False
        self.cmp_btn.configure(text='Compare')
        self.items = items
        self._fill()

    @staticmethod
    def _when(i: sy.SyncItem) -> str:
        a = core.fmt_time(i.mtime) if i.mtime else '—'
        b = core.fmt_time(i.target_mtime) if i.target_mtime else '—'
        return f'{a}  →  {b}' if i.target_mtime or i.kind == 'conflict' or i.kind == 'changed' else a

    def _fill(self):
        self.tree.delete(*self.tree.get_children())
        for n, i in enumerate(self.items):
            arrow = {'upload': '↑ ', 'download': '↓ ', 'delete_remote': '✕ ', 'delete_local': '✕ '}[i.action]
            name = i.rel + ('/' if i.is_dir else '')
            self.tree.insert('', 'end', iid=str(n), text=f"  {'☑' if i.checked else '☐'}  {arrow}{name}",
                             values=(i.label, '' if i.is_dir else core.human_size(i.size), self._when(i), i.note),
                             tags=(KIND_TAG[i.kind],))
        self.hint.place_forget()
        if not self.items:
            self.hint.configure(text='The two folders are identical - nothing to do.')
            self.hint.place(relx=0.5, rely=0.5, anchor='center')
        self._summarize()

    def _summarize(self):
        c = {'new': 0, 'changed': 0, 'delete': 0, 'conflict': 0}
        for i in self.items:
            c[i.kind] += 1
        ticked = sum(1 for i in self.items if i.checked)
        if not self.items:
            self.summary.configure(text='Nothing to do.', text_color=th.OK)
            self.run_btn.configure(state='disabled', text='Synchronize')
            return
        self.summary.configure(text=f"{c['new']} new · {c['changed']} changed · {c['delete']} to delete · "
                                    f"{c['conflict']} conflicts      {ticked} ticked", text_color=th.TEXT)
        self.run_btn.configure(state='normal' if ticked else 'disabled',
                               text=f"Synchronize {ticked} item{'s' if ticked != 1 else ''}")

    def _row_item(self, iid: str) -> Optional[sy.SyncItem]:
        try:
            return self.items[int(iid)]
        except (ValueError, IndexError):
            return None

    def _toggle(self, iid: str):
        i = self._row_item(iid)
        if i is not None:
            i.checked = not i.checked
            self.tree.item(iid, text=self.tree.item(iid, 'text').replace('☑', '☐', 1) if not i.checked
                           else self.tree.item(iid, 'text').replace('☐', '☑', 1))
            self._summarize()

    def _click(self, e):
        row = self.tree.identify_row(e.y)
        region = self.tree.identify_region(e.x, e.y)
        if row and region in ('tree', 'cell') and e.x < 70:
            self._toggle(row)
            return 'break'
        return None

    def _space(self, e):
        for iid in self.tree.selection():
            self._toggle(iid)
        return 'break'

    def set_all(self, on: bool):
        for i in self.items:
            i.checked = on
        self._fill()

    def toggle_all(self):
        self.set_all(not all(i.checked for i in self.items))

    def run(self):
        todo = [i for i in self.items if i.checked]
        if not todo:
            return
        dels = [i for i in todo if i.kind == 'delete']
        if dels:
            names = [('[folder] ' if i.is_dir else '') + i.rel for i in dels]
            side = 'the server' if dels[0].action == 'delete_remote' else 'this PC'
            if not self.app.choose('Delete from ' + side + '?',
                                   f'{len(dels)} item(s) that exist only on {side} will be permanently deleted. '
                                   'This cannot be undone.',
                                   [('Cancel', False, 'plain'), (f'Delete {len(dels)}', True, 'danger')],
                                   details=names[:40], icon='danger', width=520):
                return
        local, remote = self.v_local.get().strip(), self.v_remote.get().strip() or '/'
        self.close()
        self.app.run_sync_items(todo, local, remote)


# ------------------------------------------------------------------------------- preview
class PreviewWindow(BigDialog):
    COLORS = {
        'dark': dict(bg='#0f1311', fg='#e7ece8', comment='#7d8b83', tag='#a3e635', attr='#f0b44c', string='#7dd3fc',
                     key='#f0b44c', number='#fb923c', keyword='#c084fc', section='#a3e635', time='#8c9890',
                     error='#f87171', warn='#fbbf24', info='#4ade80', gutter='#5d6a62'),
        'light': dict(bg='#fbfcfb', fg='#16201a', comment='#6b7a70', tag='#3f6610', attr='#b45309', string='#0369a1',
                      key='#b45309', number='#c2410c', keyword='#7e22ce', section='#3f6610', time='#5d6a62',
                      error='#b91c1c', warn='#b45309', info='#15803d', gutter='#9aa7a0'),
    }

    def __init__(self, app, sess, path: str, size: int, mtime: Optional[int] = None):
        name = posixpath.basename(path)
        super().__init__(app, f'Preview - {name}', 860, 640, modal=False, minsize=(560, 380))
        self.app, self.sess, self.path, self.size = app, sess, path, size
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        head = ctk.CTkFrame(self, fg_color='transparent')
        head.grid(row=0, column=0, sticky='ew', padx=20, pady=(16, 2))
        ctk.CTkLabel(head, text=name, font=app.f_title, text_color=th.TEXT, anchor='w').pack(side='left')
        ctk.CTkLabel(head, text=f'{core.human_size(size)}' + (f'  ·  {core.fmt_time(mtime)}' if mtime else ''),
                     font=app.f_small, text_color=th.MUTED).pack(side='left', padx=(12, 0), pady=(5, 0))
        self.note = ctk.CTkLabel(self, text='Loading …', font=app.f_small, text_color=th.MUTED, anchor='w')
        self.note.grid(row=1, column=0, sticky='ew', padx=20)
        self.body = ctk.CTkFrame(self, fg_color=th.PANEL2, corner_radius=12)
        self.body.grid(row=2, column=0, sticky='nsew', padx=20, pady=(8, 8))
        self.body.rowconfigure(0, weight=1)
        self.body.columnconfigure(0, weight=1)
        foot = ctk.CTkFrame(self, fg_color='transparent')
        foot.grid(row=3, column=0, sticky='ew', padx=20, pady=(0, 16))
        self.edit_btn = accent_btn(foot, app, 'Edit', self._edit, 80)
        self.edit_btn.pack(side='right')
        plain_btn(foot, app, 'Close', self.close, 80).pack(side='right', padx=(0, 8))
        plain_btn(foot, app, 'Download', self._download, 100).pack(side='right', padx=(0, 8))
        self.text = None
        self.preview = None
        self._img = None
        self._fetch()

    def _fetch(self):
        s = self.sess.conn
        if s is None:
            self.note.configure(text='Not connected.')
            return
        app, sess, path, size = self.app, self.sess, self.path, self.size

        def work():
            try:
                p = mt.fetch_preview_standalone(lambda: core.PooledRemote(s), path, size)
                app.post(lambda: self._show(p), sess)
            except Exception as e:
                msg = core.friendly_error(e, s.host, s.port, s.protocol)
                app.post(lambda: self._failed(msg), sess)
        app.spawn(work).start()

    def _alive(self):
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _failed(self, msg):
        if self._alive():
            self.note.configure(text='Could not load the preview: ' + msg, text_color=th.DANGER)

    def _show(self, p: 'mt.Preview'):
        if not self._alive():
            return
        self.preview = p
        for w in self.body.winfo_children():
            w.destroy()
        self.note.configure(text=p.note or {'text': 'Read-only preview of the server copy.', 'image': '',
                                            'binary': p.note, 'toolarge': p.note}.get(p.kind, ''),
                            text_color=th.MUTED)
        if p.kind == 'text':
            self._show_text(p)
        elif p.kind == 'image':
            self._show_image(p)
        else:
            ctk.CTkLabel(self.body, text=p.note or 'No preview.', font=self.app.f_base,
                         text_color=th.MUTED).place(relx=0.5, rely=0.5, anchor='center')

    def _show_text(self, p):
        c = self.COLORS[self.app.mode]
        f = self.app.f_mono
        t = tk.Text(self.body, wrap='none', bg=c['bg'], fg=c['fg'], insertbackground=c['fg'], relief='flat', bd=0,
                    padx=12, pady=10, font=f, highlightthickness=0,
                    selectbackground='#365314' if self.app.mode == 'dark' else '#bbf7d0', selectforeground=c['fg'],
                    undo=False)
        sy_ = ctk.CTkScrollbar(self.body, command=t.yview, corner_radius=6, width=12)
        sx = ctk.CTkScrollbar(self.body, command=t.xview, orientation='horizontal', corner_radius=6, height=12)
        t.configure(yscrollcommand=sy_.set, xscrollcommand=sx.set)
        t.grid(row=0, column=0, sticky='nsew', padx=(2, 0), pady=(2, 0))
        sy_.grid(row=0, column=1, sticky='ns', padx=2)
        sx.grid(row=1, column=0, sticky='ew', padx=2)
        for tag in ('comment', 'tag', 'attr', 'string', 'key', 'number', 'keyword', 'section', 'time', 'error',
                    'warn', 'info'):
            t.tag_configure(tag, foreground=c[tag])
        t.tag_configure('comment', font=(f.cget('family'), f.cget('size'), 'italic'))
        t.tag_configure('section', font=(f.cget('family'), f.cget('size'), 'bold'))
        t.tag_raise('time')
        t.insert('1.0', p.text)
        for tag, s, e in mt.highlight(p.text, p.syntax):
            t.tag_add(tag, f'1.0+{s}c', f'1.0+{e}c')
        if p.truncated and p.syntax == 'log':
            t.see('end')
        t.configure(state='disabled')
        self.text = t
        t.bind('<Control-a>', lambda e: (t.tag_add('sel', '1.0', 'end'), 'break')[1])

    def _show_image(self, p):
        try:
            im = Image.open(io.BytesIO(p.data))
            im.load()
        except Exception as e:
            ctk.CTkLabel(self.body, text=f'Could not read this image ({e}).', font=self.app.f_base,
                         text_color=th.MUTED).place(relx=0.5, rely=0.5, anchor='center')
            return
        w, h = im.size
        self.note.configure(text=f'{w} × {h} px')
        box = (780, 480)
        scale = min(box[0] / w, box[1] / h, 1.0)
        shown = (im.convert('RGBA').resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
                 if scale < 1 else im.convert('RGBA'))
        self._img = ctk.CTkImage(shown, size=shown.size)
        ctk.CTkLabel(self.body, text='', image=self._img).place(relx=0.5, rely=0.5, anchor='center')

    def _edit(self):
        self.close()
        self.app.edit_remote_path(self.path, self.sess)

    def _download(self):
        self.app.start_download([(self.path, False, self.size)], self.app.local_path)


# --------------------------------------------------------------------------- editing list
class EditingDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, 'Files being edited', 520)
        body = ctk.CTkFrame(self, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=22, pady=(20, 8))
        ctk.CTkLabel(body, text='Editing in place', font=app.f_title, text_color=th.TEXT, anchor='w').pack(fill='x')
        ctk.CTkLabel(body, text='Every time you save in your editor, the file is uploaded again. '
                                'Stop editing when you are done - the temporary copy is deleted.',
                     font=app.f_small, text_color=th.MUTED, wraplength=470, justify='left',
                     anchor='w').pack(fill='x', pady=(6, 10))
        any_ = False
        for sess in app.sessions:
            for s in (list(sess.edit.sessions.values()) if sess.edit else []):
                any_ = True
                row = ctk.CTkFrame(body, fg_color=th.PANEL2, corner_radius=10)
                row.pack(fill='x', pady=3)
                state = {'editing': f'saved {s.uploads}×' if s.uploads else 'waiting for a save',
                         'uploading': 'saving …', 'error': 'last save failed'}.get(s.state, s.state)
                ctk.CTkLabel(row, text=posixpath.basename(s.remote), font=app.f_bold, text_color=th.TEXT,
                             anchor='w').pack(side='left', padx=(12, 6), pady=8)
                ctk.CTkLabel(row, text=f'{sess.title} · {state}', font=app.f_small,
                             text_color=th.MUTED).pack(side='left')
                ctk.CTkButton(row, text='Stop', width=60, height=28, corner_radius=8, font=app.f_small,
                              fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                              command=lambda m=sess.edit, k=s.key: (m.stop(k), self.destroy())).pack(side='right', padx=8)
                ctk.CTkButton(row, text='Save now', width=80, height=28, corner_radius=8, font=app.f_small,
                              fg_color=th.PANEL3, hover_color=th.BORDER, text_color=th.TEXT,
                              command=lambda m=sess.edit, k=s.key: app.spawn(lambda: m.sync_now(k)).start()).pack(side='right')
        if not any_:
            ctk.CTkLabel(body, text='Nothing is being edited.', font=app.f_base, text_color=th.MUTED).pack(pady=12)
        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x', padx=22, pady=(10, 20))
        plain_btn(row, app, 'Close', self.destroy).pack(side='right')
