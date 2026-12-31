"""MadDrop - saved sites ("site manager"), encrypted passwords and site import.

* Passwords are encrypted before they touch the disk:
    - Windows: DPAPI (CryptProtectData through ctypes) - tied to the Windows user, no prompt.
    - elsewhere (or when forced): a master password -> scrypt -> Fernet (AES) key.
* Old plain-text entries in mod_uploader_profiles.json are migrated and the plain text wiped.
* Sites live in folders ("Game servers/7 Days to Die"); each has name, protocol, host, port, user,
  default local / remote folders and notes.
* A sitemanager.xml from another FTP program can be imported (folders, hosts, users, passwords).
"""
from __future__ import annotations

import base64
import ctypes
import os
import sys
import xml.etree.ElementTree as ET
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import mod_core as core

try:
    from cryptography.fernet import Fernet, InvalidToken
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
except Exception:
    Fernet = None
    InvalidToken = Exception
    Scrypt = None

_ENTROPY = b'ModDrop.sites.v1'
_CHECK_TEXT = 'moddrop-vault-ok'


class VaultError(Exception):
    pass


class VaultLocked(VaultError):
    """The master password has not been entered yet."""


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data: bytes) -> bytes:
    """CryptProtectData: only this Windows user on this PC can decrypt the result."""
    if sys.platform != 'win32':
        raise VaultError('DPAPI is only available on Windows')
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
                                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(_Blob)]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    bin_, keep1 = _blob(data)
    ent, keep2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt32.CryptProtectData(ctypes.byref(bin_), 'ModDrop', ctypes.byref(ent), None, None, 0,
                                    ctypes.byref(out)):
        raise VaultError('Windows could not encrypt the password (CryptProtectData failed)')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def dpapi_unprotect(data: bytes) -> bytes:
    if sys.platform != 'win32':
        raise VaultError('DPAPI is only available on Windows')
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(_Blob), ctypes.POINTER(wintypes.LPWSTR),
                                           ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(_Blob)]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    bin_, keep1 = _blob(data)
    ent, keep2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt32.CryptUnprotectData(ctypes.byref(bin_), None, ctypes.byref(ent), None, None, 0,
                                      ctypes.byref(out)):
        raise VaultError('Windows could not decrypt the saved password (different Windows user or PC?)')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


class Vault:
    """Encrypts / decrypts password strings. `state` is a dict stored inside the profiles file
    (it holds only the scrypt salt and a check value - never a key or password)."""

    def __init__(self, state: dict, backend: Optional[str] = None):
        self.state = state
        self.backend = backend or ('dpapi' if sys.platform == 'win32' else 'master')
        self._fernet = None

    @property
    def uses_master(self) -> bool:
        return self.backend == 'master'

    @property
    def has_master(self) -> bool:
        return bool(self.state.get('salt'))

    @property
    def unlocked(self) -> bool:
        return self.backend == 'dpapi' or self._fernet is not None

    def _derive(self, password: str, salt: bytes):
        if Scrypt is None or Fernet is None:
            raise VaultError("The 'cryptography' package is needed for the master password. Run: pip install cryptography")
        key = Scrypt(salt=salt, length=32, n=32768, r=8, p=1).derive(password.encode('utf-8'))
        return Fernet(base64.urlsafe_b64encode(key))

    def set_master(self, password: str):
        if not password:
            raise VaultError('The master password cannot be empty')
        salt = os.urandom(16)
        f = self._derive(password, salt)
        self.state['kdf'] = 'scrypt'
        self.state['salt'] = base64.b64encode(salt).decode()
        self.state['check'] = f.encrypt(_CHECK_TEXT.encode()).decode()
        self._fernet = f

    def unlock(self, password: str) -> bool:
        if self.backend == 'dpapi':
            return True
        if not self.has_master:
            return False
        try:
            f = self._derive(password, base64.b64decode(self.state['salt']))
            if f.decrypt(self.state['check'].encode()).decode() != _CHECK_TEXT:
                return False
        except (InvalidToken, ValueError):
            return False
        self._fernet = f
        return True

    def lock(self):
        self._fernet = None

    def encrypt(self, plain: str) -> str:
        if self.backend == 'dpapi':
            return 'dpapi:' + base64.b64encode(dpapi_protect(plain.encode('utf-8'))).decode()
        if self._fernet is None:
            raise VaultLocked('Enter your master password first.')
        return 'fernet:' + self._fernet.encrypt(plain.encode('utf-8')).decode()

    def decrypt(self, token: str) -> str:
        kind, _, body = token.partition(':')
        if kind == 'dpapi':
            return dpapi_unprotect(base64.b64decode(body)).decode('utf-8')
        if kind == 'fernet':
            if self._fernet is None:
                raise VaultLocked('Enter your master password first.')
            try:
                return self._fernet.decrypt(body.encode()).decode('utf-8')
            except InvalidToken as e:
                raise VaultError('The saved password cannot be decrypted with this master password') from e
        raise VaultError('Unknown password format')


IMPORT_FOLDER = 'Imported sites'


@dataclass
class ImportResult:
    added: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    folders: int = 0


SITE_FIELDS = ('preset', 'protocol', 'host', 'port', 'username', 'folder', 'notes', 'local_dir',
               'remote_dir', 'last_remote_path', 'key_file')


class SiteStore(core.ProfileStore):
    """ProfileStore + folders, notes, default dirs and encrypted passwords."""

    def __init__(self, path: Optional[Path] = None, backend: Optional[str] = None):
        super().__init__(path)
        self.data.setdefault('folders', [])
        self.data.setdefault('vault', {})
        self.vault = Vault(self.data['vault'], backend)

    # -- passwords ---------------------------------------------------------------------------
    def password(self, name: str) -> Optional[str]:
        tok = self.data['profiles'].get(name, {}).get('password_enc')
        if not tok:
            return None
        return self.vault.decrypt(tok)

    def has_password(self, name: str) -> bool:
        return bool(self.data['profiles'].get(name, {}).get('password_enc'))

    def put_site(self, name: str, profile: dict, password: Optional[str] = None, keep_password: bool = True):
        """Save a site. `password`: str = encrypt and store, None = keep what is stored (or none)."""
        old = self.data['profiles'].get(name, {})
        prof = {k: profile[k] for k in SITE_FIELDS if k in profile}
        prof.setdefault('last_remote_path', old.get('last_remote_path', ''))
        if password is not None and password != '':
            prof['password_enc'] = self.vault.encrypt(password)
        elif keep_password and old.get('password_enc'):
            prof['password_enc'] = old['password_enc']
        folder = prof.get('folder', '').strip('/ ')
        prof['folder'] = folder
        self._ensure_folder(folder)
        self.data['profiles'][name] = prof
        self.data['last_profile'] = name
        self.save()

    def forget_password(self, name: str):
        if name in self.data['profiles']:
            self.data['profiles'][name].pop('password_enc', None)
            self.save()

    def rename_site(self, old: str, new: str) -> bool:
        if old not in self.data['profiles'] or new in self.data['profiles']:
            return False
        self.data['profiles'][new] = self.data['profiles'].pop(old)
        if self.data.get('last_profile') == old:
            self.data['last_profile'] = new
        self.save()
        return True

    def unique_name(self, name: str) -> str:
        if name not in self.data['profiles']:
            return name
        n = 2
        while f'{name} ({n})' in self.data['profiles']:
            n += 1
        return f'{name} ({n})'

    def plain_count(self) -> int:
        return sum(1 for p in self.data['profiles'].values() if 'password' in p)

    def migrate_plaintext(self) -> int:
        """Encrypt every old plain 'password' and remove the plain text. A password is wiped only
        after the encrypted copy decrypts back to the same text. Returns how many were migrated
        (0 and nothing touched if the vault is locked / has no master password yet)."""
        todo = [n for n, p in self.data['profiles'].items() if 'password' in p]
        if not todo:
            return 0
        if self.vault.uses_master and not self.vault.unlocked:
            return 0
        done = 0
        for n in todo:
            p = self.data['profiles'][n]
            plain = p['password']
            if plain:
                try:
                    tok = self.vault.encrypt(plain)
                    if self.vault.decrypt(tok) != plain:
                        continue
                except VaultError:
                    continue
                p['password_enc'] = tok
            del p['password']
            done += 1
        if done:
            self.save()
        return done

    # -- folders -----------------------------------------------------------------------------
    def _ensure_folder(self, path: str):
        parts = [p for p in path.split('/') if p]
        for i in range(1, len(parts) + 1):
            f = '/'.join(parts[:i])
            if f not in self.data['folders']:
                self.data['folders'].append(f)

    def add_folder(self, path: str):
        self._ensure_folder(path.strip('/ '))
        self.save()

    def rename_folder(self, old: str, new: str):
        new = new.strip('/ ')

        def mv(p: str) -> str:
            return new + p[len(old):] if p == old or p.startswith(old + '/') else p
        self.data['folders'] = sorted({mv(f) for f in self.data['folders']})
        for p in self.data['profiles'].values():
            p['folder'] = mv(p.get('folder', ''))
        self._ensure_folder(new)
        self.save()

    def delete_folder(self, path: str):
        """Removes the folder; its sites move up one level (nothing is deleted)."""
        parent = path.rpartition('/')[0]
        self.data['folders'] = [f for f in self.data['folders'] if f != path and not f.startswith(path + '/')]
        for p in self.data['profiles'].values():
            f = p.get('folder', '')
            if f == path:
                p['folder'] = parent
            elif f.startswith(path + '/'):
                p['folder'] = (parent + '/' if parent else '') + f[len(path) + 1:]
        self.save()

    def move_site(self, name: str, folder: str):
        if name in self.data['profiles']:
            folder = folder.strip('/ ')
            self.data['profiles'][name]['folder'] = folder
            self._ensure_folder(folder)
            self.save()

    def tree(self) -> dict:
        """{'folders': {name: subtree}, 'sites': [names]} - for the site manager list."""
        root = {'folders': {}, 'sites': []}

        def node(path: str) -> dict:
            n = root
            for part in [p for p in path.split('/') if p]:
                n = n['folders'].setdefault(part, {'folders': {}, 'sites': []})
            return n
        for f in self.data['folders']:
            node(f)
        for name in self.names():
            node(self.data['profiles'][name].get('folder', ''))['sites'].append(name)
        return root

    # -- another MadDrop / ModDrop profiles file ---------------------------------------------
    def import_maddrop(self, source) -> ImportResult:
        """Bring in the sites (with folders, notes and saved passwords), bookmarks and backup jobs
        of another mod_uploader_profiles.json - an older copy, a backup, another folder. A site
        that is already here (same protocol, host, port and user) is left alone, except that it
        gets the saved password if it has none. Nothing here is overwritten."""
        import json
        with open(source, 'r', encoding='utf-8') as fh:
            other = json.load(fh)
        if not isinstance(other, dict) or not isinstance(other.get('profiles'), dict):
            raise ValueError('That is not a MadDrop / ModDrop sites file (mod_uploader_profiles.json).')
        res = ImportResult()

        def ident(p: dict):
            return (str(p.get('protocol', '')).upper(), str(p.get('host', '')).lower(), str(p.get('port', '')),
                    str(p.get('username', '')))
        mine = {ident(p): n for n, p in self.data['profiles'].items()}
        renamed = {}
        for name, prof in other['profiles'].items():
            if not isinstance(prof, dict):
                continue
            token = self._usable_password(prof)
            have = mine.get(ident(prof))
            if have is not None:
                if token and not self.data['profiles'][have].get('password_enc'):
                    self.data['profiles'][have]['password_enc'] = token
                    res.added.append(f'{have} (password)')
                else:
                    res.skipped.append(f'{name}: already here')
                renamed[name] = have
                continue
            new = self.unique_name(name)
            renamed[name] = new
            p = {k: prof[k] for k in SITE_FIELDS if k in prof}
            p['folder'] = str(p.get('folder', '')).strip('/ ')
            if token:
                p['password_enc'] = token
            elif prof.get('password_enc') or prof.get('password'):
                res.skipped.append(f'{new}: password not brought over (type it once)')
            self._ensure_folder(p['folder'])
            self.data['profiles'][new] = p
            mine[ident(p)] = new
            res.added.append(new)
        for f in other.get('folders') or []:
            if isinstance(f, str):
                self._ensure_folder(f.strip('/ '))
        theirs = other.get('settings') if isinstance(other.get('settings'), dict) else {}
        mine_set = self.data.setdefault('settings', {})
        for key, marks in (theirs.get('bookmarks') or {}).items():
            have = mine_set.setdefault('bookmarks', {}).setdefault(key, [])
            have.extend(m for m in marks if m not in have)
        ids = {j.get('id') for j in mine_set.get('backups') or []}
        for job in theirs.get('backups') or []:
            if isinstance(job, dict) and job.get('id') not in ids and job.get('site') in renamed:
                mine_set.setdefault('backups', []).append(dict(job, site=renamed[job['site']], windows_task=False))
        self.save()
        return res

    def _usable_password(self, prof: dict) -> Optional[str]:
        """The site's saved password as a token this vault can read, or None. DPAPI tokens work
        for the same Windows user on the same PC; an old plain-text password is encrypted now."""
        tok = prof.get('password_enc')
        try:
            if tok:
                self.vault.decrypt(tok)
                return tok
            if prof.get('password'):
                return self.vault.encrypt(prof['password'])
        except Exception:
            return None
        return None

    # -- sitemanager.xml ---------------------------------------------------------------------
    def import_sitemanager(self, source, into_folder: str = IMPORT_FOLDER) -> ImportResult:
        """`source`: path to sitemanager.xml, or the XML text. Returns what was added / skipped."""
        sites, skipped, nfolders = parse_sitemanager(source)
        res = ImportResult(skipped=skipped, folders=nfolders)
        for s in sites:
            folder = '/'.join(x for x in (into_folder, s['folder']) if x)
            name = self.unique_name(s['name'])
            prof = {k: s[k] for k in ('protocol', 'host', 'port', 'username', 'notes', 'local_dir', 'remote_dir')}
            prof['folder'] = folder
            prof['preset'] = 'Custom'
            try:
                self.put_site(name, prof, password=s.get('password') or None)
            except VaultLocked:
                self.put_site(name, prof)
                res.skipped.append(f'{name}: password not imported (unlock the vault first)')
            res.added.append(name)
        return res


_SM_PROTOCOL = {'0': 'FTP', '7': 'FTP', '1': 'SFTP', '3': 'FTPS', '4': 'FTPS', '5': 'FTPS'}


def _sm_remote_dir(text: str) -> str:
    """The file stores '1 0 4 /var 3 log' = type, prefix-length, then (length, segment) pairs."""
    text = (text or '').strip()
    if not text:
        return ''
    try:
        parts = text.split(' ', 2)
        rest = parts[2] if len(parts) > 2 else ''
        segs = []
        while rest:
            ln, _, rest = rest.partition(' ')
            n = int(ln)
            segs.append(rest[:n])
            rest = rest[n:].lstrip(' ')
        path = '/' + '/'.join(s.strip('/') for s in segs if s.strip('/'))
        return path
    except (ValueError, IndexError):
        return ''


def parse_sitemanager(source) -> Tuple[List[dict], List[str], int]:
    if isinstance(source, (str, os.PathLike)) and not str(source).lstrip().startswith('<'):
        root = ET.parse(str(source)).getroot()
    else:
        root = ET.fromstring(source if isinstance(source, (str, bytes)) else str(source))
    servers = root.find('Servers')
    if servers is None:
        raise ValueError('This is not a sitemanager.xml (no <Servers> section).')
    sites = []
    skipped = []
    count = [0]

    def text(el, tag, default=''):
        c = el.find(tag)
        return (c.text or default).strip() if c is not None and c.text is not None else default

    def walk(el, path: str):
        for child in el:
            if child.tag == 'Folder':
                name = (child.text or '').strip() or 'Folder'
                count[0] += 1
                walk(child, f'{path}/{name}' if path else name)
            elif child.tag == 'Server':
                host = text(child, 'Host')
                name = text(child, 'Name') or host
                proto = _SM_PROTOCOL.get(text(child, 'Protocol', '0'))
                if not host:
                    skipped.append(f'{name}: no host')
                    continue
                if proto is None:
                    skipped.append(f"{name}: unsupported protocol ({text(child, 'Protocol')})")
                    continue
                try:
                    port = int(text(child, 'Port', '0')) or core.DEFAULT_PORTS[proto]
                except ValueError:
                    port = core.DEFAULT_PORTS[proto]
                user = text(child, 'User')
                pw = ''
                logon = text(child, 'Logontype', '1')
                if logon == '0':
                    user, pw = 'anonymous', 'anonymous@'
                else:
                    pe = child.find('Pass')
                    if pe is not None and pe.text:
                        enc = pe.get('encoding', '')
                        if enc == 'base64':
                            try:
                                pw = base64.b64decode(pe.text).decode('utf-8', 'replace')
                            except ValueError:
                                pw = ''
                        elif enc == '':
                            pw = pe.text
                        if enc == 'crypt':
                            skipped.append(f'{name}: password is protected by a master password - not imported')
                sites.append({'name': name, 'folder': path, 'protocol': proto, 'host': host, 'port': port,
                              'username': user, 'password': pw, 'notes': text(child, 'Comments'),
                              'local_dir': text(child, 'LocalDir'),
                              'remote_dir': _sm_remote_dir(text(child, 'RemoteDir'))})
    walk(servers, '')
    return sites, skipped, count[0]
