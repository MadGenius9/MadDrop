"""
MadDrop - look & feel: colour palettes, fonts, and every icon/logo (drawn with Pillow,
so there are no image files to lose and the .exe needs no extra data).
"""
from __future__ import annotations

import os
import sys
import tkinter.font as tkfont
from typing import Dict, Tuple

from PIL import Image, ImageDraw, ImageFilter

APP_TITLE = 'MadDrop'
TAGLINE = 'fast file transfer'

# (light, dark) pairs - CustomTkinter picks the one for the current mode
ACCENT = ('#4d7c0f', '#a3e635')
ACCENT_HOVER = ('#3f6610', '#bef264')
ACCENT_TEXT = ('#ffffff', '#0b0f0a')
RUST = ('#c2410c', '#f97316')
DANGER = ('#b91c1c', '#f87171')
OK = ('#15803d', '#4ade80')
BG = ('#e9ede9', '#0b0d0c')
PANEL = ('#ffffff', '#131715')
PANEL2 = ('#f1f4f1', '#1a1f1c')
PANEL3 = ('#e2e8e3', '#232a25')
BORDER = ('#cfd7d0', '#2a322d')
TEXT = ('#16201a', '#e7ece8')
MUTED = ('#5d6a62', '#8c9890')

# plain-Tk widgets (the file lists) need concrete colours per mode
TREE = {
    'dark': dict(bg='#131715', alt='#171c19', fg='#e7ece8', muted='#8c9890', sel='#243b12', sel_fg='#d9f99d',
                 head='#1a1f1c', head_fg='#8c9890', border='#2a322d', drop='#4d7c0f', drop_fg='#f7fee7'),
    'light': dict(bg='#ffffff', alt='#f5f8f5', fg='#16201a', muted='#5d6a62', sel='#dcefc0', sel_fg='#1a2e05',
                  head='#f1f4f1', head_fg='#5d6a62', border='#cfd7d0', drop='#a3e635', drop_fg='#14210a'),
}


def pick(pair: Tuple[str, str], mode: str) -> str:
    return pair[1] if mode == 'dark' else pair[0]


def pick_font(root) -> str:
    """Segoe UI on Windows, else Inter, then DejaVu Sans, then whatever Tk offers."""
    fams = {f.lower(): f for f in tkfont.families(root)}
    order = ['segoe ui', 'inter', 'sf pro text', 'helvetica neue', 'noto sans', 'dejavu sans', 'ubuntu']
    if sys.platform != 'win32':
        order = order[1:]
    for name in order:
        if name in fams:
            return fams[name]
    return tkfont.nametofont('TkDefaultFont', root).actual('family')


def pick_mono(root) -> str:
    fams = {f.lower(): f for f in tkfont.families(root)}
    for name in ('cascadia mono', 'consolas', 'jetbrains mono', 'dejavu sans mono', 'menlo', 'courier new'):
        if name in fams:
            return fams[name]
    return 'Courier'


# ------------------------------------------------------------------------------ drawing helpers
def _hex(c: str, a: int = 255):
    c = c.lstrip('#')
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), a


def _canvas(size: int, scale: int = 4):
    s = size * scale
    img = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img), s


def draw_logo(size: int = 256) -> Image.Image:
    """Rounded dark tile, toxic-green drop-arrow falling into an open crate."""
    big = 1024
    img = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    # tile with a soft vertical gradient
    grad = Image.new('RGBA', (big, big))
    gd = ImageDraw.Draw(grad)
    for y in range(big):
        t = y / big
        gd.line([(0, y), (big, y)], fill=(int(30 - 18 * t), int(36 - 20 * t), int(32 - 20 * t), 255))
    mask = Image.new('L', (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, big - 1, big - 1], radius=int(big * 0.23), fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([10, 10, big - 11, big - 11], radius=int(big * 0.23) - 6, outline=_hex('#a3e635', 150), width=14)
    lime, lime2 = _hex('#a3e635'), _hex('#65a30d')
    # crate
    d.polygon([(190, 560), (834, 560), (790, 800), (234, 800)], fill=lime2)
    d.rounded_rectangle([150, 520, 874, 600], radius=34, fill=lime)
    for x in (400, 624):
        d.line([(x, 620), (x - 10, 780)], fill=_hex('#2f4a0b'), width=22)
    # arrow
    d.polygon([(512, 520), (330, 330), (448, 330), (448, 130), (576, 130), (576, 330), (694, 330)], fill=lime)
    glow = img.filter(ImageFilter.GaussianBlur(26))
    out = Image.alpha_composite(Image.new('RGBA', (big, big), (0, 0, 0, 0)), glow)
    out = Image.alpha_composite(out, img)
    return out.resize((size, size), Image.LANCZOS)


ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def draw_logo_icon(size: int) -> Image.Image:
    """The logo for the .ico / taskbar. Large sizes = the normal logo. Small sizes (<=48 px)
    get a BOLD variant: thick green frame, fat arrow, solid tray, no glow or slats, so it
    still reads at 16 px."""
    if size >= 64:
        return draw_logo(size)
    big = 1024
    img = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    mask = Image.new('L', (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, big - 1, big - 1], radius=int(big * 0.22), fill=255)
    tile = Image.new('RGBA', (big, big), (16, 22, 16, 255))
    img.paste(tile, (0, 0), mask)
    d = ImageDraw.Draw(img)
    lime = _hex('#bef264')
    d.rounded_rectangle([20, 20, big - 21, big - 21], radius=int(big * 0.22) - 12, outline=lime, width=64)
    # fat arrow
    d.polygon([(512, 600), (200, 290), (400, 290), (400, 80), (624, 80), (624, 290), (824, 290)], fill=lime)
    # solid tray
    d.polygon([(130, 600), (894, 600), (810, 900), (214, 900)], fill=lime)
    return img.resize((size, size), Image.LANCZOS)


def write_ico(path: str, sizes=ICON_SIZES) -> None:
    """Multi-size .ico where every size is drawn separately. Sizes < 256 are classic 32-bit
    BMP entries (what every Windows version and Tk's LoadImage understand); 256 is PNG."""
    import io
    import struct
    entries = []
    for sz in sizes:
        im = draw_logo_icon(sz).convert('RGBA')
        if sz >= 256:
            buf = io.BytesIO()
            im.save(buf, 'PNG')
            data = buf.getvalue()
        else:
            px = im.load()
            rows = []
            for y in range(sz - 1, -1, -1):
                rows.append(b''.join(struct.pack('<BBBB', px[x, y][2], px[x, y][1], px[x, y][0], px[x, y][3])
                                     for x in range(sz)))
            xor = b''.join(rows)
            and_row = b'\x00' * ((sz + 31) // 32 * 4)
            hdr = struct.pack('<IiiHHIIiiII', 40, sz, sz * 2, 1, 32, 0, len(xor), 0, 0, 0, 0)
            data = hdr + xor + and_row * sz
        entries.append((sz, data))
    out = struct.pack('<HHH', 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    body = b''
    for sz, data in entries:
        wh = 0 if sz >= 256 else sz
        out += struct.pack('<BBBBHHII', wh, wh, 0, 0, 1, 32, len(data), offset + len(body))
        body += data
    with open(path, 'wb') as fh:
        fh.write(out + body)


def save_assets(folder: str) -> None:
    os.makedirs(folder, exist_ok=True)
    draw_logo(256).save(os.path.join(folder, 'maddrop.png'))
    write_ico(os.path.join(folder, 'maddrop.ico'))


def resource_path(name: str) -> str:
    """A bundled data file: next to the .py files, or inside the PyInstaller bundle (_MEIPASS)."""
    base = getattr(sys, '_MEIPASS', None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


_ICO_PATH = None


def icon_file() -> str:
    """Path of maddrop.ico. The built app has it bundled; run from the source files there is none,
    so it is drawn once into the temp folder. Without an .ico, CustomTkinter puts its own blue
    icon on the window (and the taskbar) about 200 ms after it opens."""
    global _ICO_PATH
    if _ICO_PATH and os.path.exists(_ICO_PATH):
        return _ICO_PATH
    ico = resource_path('maddrop.ico')
    if not os.path.exists(ico):
        import tempfile
        # drawn once (it takes a few hundred ms) and reused; the name changes with this file, so a
        # new version with a different logo draws it again
        try:
            stamp = int(os.path.getmtime(os.path.abspath(__file__)))
        except OSError:
            stamp = 0
        ico = os.path.join(tempfile.gettempdir(), f'maddrop_icon_{stamp}.ico')
        if os.path.exists(ico) and os.path.getsize(ico) > 0:
            _ICO_PATH = ico
            return ico
        tmp = f'{ico}.{os.getpid()}.tmp'
        try:
            write_ico(tmp)
            os.replace(tmp, ico)        # atomic: two MadDrops starting together can't mix it up
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            if not os.path.exists(ico):
                return ''
    _ICO_PATH = ico
    return ico


def apply_icon(win) -> None:
    """Give a Tk/CustomTkinter window the MadDrop icon (title bar + taskbar). Setting the .ico
    right away also tells CustomTkinter not to put its own blue icon on the window ~200 ms after
    it opens (it only does that when iconbitmap was never called); the later re-applies are for
    anything that still resets it."""

    def go():
        try:
            if not win.winfo_exists():
                return
        except Exception:
            return
        ico = icon_file() if sys.platform.startswith('win') else ''
        if ico:
            try:
                win.iconbitmap(default=ico)
            except Exception:
                pass
        try:
            from PIL import ImageTk
            ph = getattr(win, '_moddrop_photo', None)
            if ph is None:
                ph = win._moddrop_photo = ImageTk.PhotoImage(draw_logo_icon(64))
            win.iconphoto(True, ph)
        except Exception:
            return
    try:
        go()
        # CustomTkinter resets the icon shortly after the window appears
        win.after(250, go)
        win.after(700, go)
    except Exception:
        return


# --------------------------------------------------------------------------------- file icons
def _page(d, s, fill, fold):
    u = s / 80
    pts = [(16 * u, 6 * u), (48 * u, 6 * u), (64 * u, 22 * u), (64 * u, 74 * u), (16 * u, 74 * u)]
    d.polygon(pts, fill=_hex(fill))
    d.polygon([(48 * u, 6 * u), (64 * u, 22 * u), (48 * u, 22 * u)], fill=_hex(fold))
    return u


FILE_COLORS = {
    'xml': ('#f59e0b', '#b45309'),
    'dll': ('#a78bfa', '#6d28d9'),
    'zip': ('#fbbf24', '#a16207'),
    'text': ('#7d8c84', '#4b5852'),
    'image': ('#2dd4bf', '#0f766e'),
    'generic': ('#6b7a72', '#3f4b45'),
}
EXT_KIND = {'.xml': 'xml', '.dll': 'dll', '.zip': 'zip', '.rar': 'zip', '.7z': 'zip', '.gz': 'zip', '.tar': 'zip',
            '.txt': 'text', '.cfg': 'text', '.json': 'text', '.log': 'text', '.md': 'text', '.ini': 'text',
            '.png': 'image', '.jpg': 'image', '.jpeg': 'image', '.gif': 'image', '.bmp': 'image',
            '.webp': 'image', '.tga': 'image', '.ico': 'image'}


def kind_for(name: str) -> str:
    return EXT_KIND.get(os.path.splitext(name)[1].lower(), 'generic')


def make_icon(kind: str, size: int = 20) -> Image.Image:
    """kind: folder, folder_ok, folder_warn, up, drive, or a file kind (xml/dll/zip/text/image/generic)."""
    img, d, s = _canvas(size)
    u = s / 80
    dark = _hex('#0b0f0a')
    if kind.startswith('folder') or kind == 'up':
        body, back = '#e8a33a', '#b9791a'
        d.rounded_rectangle([6 * u, 16 * u, 36 * u, 30 * u], radius=4 * u, fill=_hex(back))
        d.rounded_rectangle([6 * u, 22 * u, 74 * u, 68 * u], radius=7 * u, fill=_hex(body))
        d.rounded_rectangle([6 * u, 22 * u, 74 * u, 32 * u], radius=5 * u, fill=_hex('#f6c15c'))
        if kind == 'up':
            d.polygon([(40 * u, 36 * u), (28 * u, 50 * u), (36 * u, 50 * u), (36 * u, 62 * u), (44 * u, 62 * u),
                       (44 * u, 50 * u), (52 * u, 50 * u)], fill=dark)
        if kind in ('folder_ok', 'folder_warn'):
            col = '#a3e635' if kind == 'folder_ok' else '#f97316'
            cx, cy, r = 62 * u, 62 * u, 17 * u
            d.ellipse([cx - r - 3 * u, cy - r - 3 * u, cx + r + 3 * u, cy + r + 3 * u], fill=_hex('#0b0d0c'))
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_hex(col))
            if kind == 'folder_ok':
                d.line([(cx - 8 * u, cy), (cx - 2 * u, cy + 7 * u), (cx + 9 * u, cy - 7 * u)], fill=dark,
                       width=int(4.2 * u), joint='curve')
            else:
                d.line([(cx, cy - 9 * u), (cx, cy + 2 * u)], fill=dark, width=int(4.4 * u))
                d.ellipse([cx - 2.6 * u, cy + 5.4 * u, cx + 2.6 * u, cy + 10.6 * u], fill=dark)
    elif kind == 'drive':
        d.rounded_rectangle([6 * u, 24 * u, 74 * u, 62 * u], radius=9 * u, fill=_hex('#5f6f66'))
        d.rounded_rectangle([6 * u, 24 * u, 74 * u, 40 * u], radius=9 * u, fill=_hex('#7d8f85'))
        d.ellipse([58 * u, 48 * u, 66 * u, 56 * u], fill=_hex('#a3e635'))
    else:
        page, fold = FILE_COLORS.get(kind, FILE_COLORS['generic'])
        _page(d, s, page, fold)
        w = int(5 * u)
        if kind == 'xml':
            d.line([(32 * u, 42 * u), (24 * u, 52 * u), (32 * u, 62 * u)], fill=dark, width=w, joint='curve')
            d.line([(48 * u, 42 * u), (56 * u, 52 * u), (48 * u, 62 * u)], fill=dark, width=w, joint='curve')
        elif kind == 'dll':
            cx, cy = 40 * u, 52 * u
            d.ellipse([cx - 12 * u, cy - 12 * u, cx + 12 * u, cy + 12 * u], outline=dark, width=w)
            d.ellipse([cx - 4 * u, cy - 4 * u, cx + 4 * u, cy + 4 * u], fill=dark)
        elif kind == 'zip':
            for i in range(5):
                x = (36 if i % 2 == 0 else 42) * u
                d.rectangle([x, (30 + i * 9) * u, x + 6 * u, (36 + i * 9) * u], fill=dark)
        elif kind == 'image':
            d.polygon([(22 * u, 66 * u), (36 * u, 44 * u), (46 * u, 58 * u), (52 * u, 50 * u), (58 * u, 66 * u)], fill=dark)
            d.ellipse([44 * u, 32 * u, 54 * u, 42 * u], fill=dark)
        else:
            for i in range(3):
                d.line([(24 * u, (40 + i * 9) * u), ((56 if i < 2 else 42) * u, (40 + i * 9) * u)], fill=dark, width=w)
    return img.resize((size, size), Image.LANCZOS)


def make_glyph(name: str, color: str, size: int = 18) -> Image.Image:
    """Simple line icons for buttons."""
    img, d, s = _canvas(size, 6)
    u = s / 24
    col = _hex(color)
    w = int(2.2 * u)

    def line(pts, width=w):
        d.line([(x * u, y * u) for x, y in pts], fill=col, width=width, joint='curve')
        for x, y in (pts[0], pts[-1]):
            d.ellipse([x * u - width / 2, y * u - width / 2, x * u + width / 2, y * u + width / 2], fill=col)

    if name == 'up':
        line([(12, 20), (12, 5)]); line([(5.5, 11), (12, 4.5), (18.5, 11)])
    elif name == 'refresh':
        d.arc([4 * u, 4 * u, 20 * u, 20 * u], start=40, end=330, fill=col, width=w)
        d.polygon([(15.5 * u, 2.5 * u), (21 * u, 8 * u), (14 * u, 9 * u)], fill=col)
    elif name == 'newfolder':
        d.rounded_rectangle([3 * u, 6 * u, 21 * u, 19 * u], radius=2.5 * u, outline=col, width=w)
        line([(12, 9.5), (12, 15.5)]); line([(9, 12.5), (15, 12.5)])
    elif name == 'download':
        line([(12, 4), (12, 15)]); line([(6.5, 10), (12, 15.5), (17.5, 10)]); line([(5, 20), (19, 20)])
    elif name == 'upload':
        line([(12, 16), (12, 5)]); line([(6.5, 10.5), (12, 5), (17.5, 10.5)]); line([(5, 20), (19, 20)])
    elif name == 'trash':
        line([(5, 7), (19, 7)]); line([(9, 7), (9.8, 4), (14.2, 4), (15, 7)])
        d.rounded_rectangle([6.5 * u, 8 * u, 17.5 * u, 20.5 * u], radius=2 * u, outline=col, width=w)
    elif name == 'rename':
        line([(5, 19), (6, 14.5), (16.5, 4), (20, 7.5), (9.5, 18), (5, 19)], width=int(1.9 * u))
    elif name == 'gear':
        d.ellipse([8 * u, 8 * u, 16 * u, 16 * u], outline=col, width=w)
        import math
        for i in range(8):
            a = math.radians(i * 45)
            x1, y1 = 12 + 6.2 * math.cos(a), 12 + 6.2 * math.sin(a)
            x2, y2 = 12 + 9.4 * math.cos(a), 12 + 9.4 * math.sin(a)
            line([(x1, y1), (x2, y2)], width=int(2.8 * u))
        d.ellipse([5.2 * u, 5.2 * u, 18.8 * u, 18.8 * u], outline=col, width=int(1.6 * u))
    elif name == 'chev_down':
        line([(5, 9), (12, 16), (19, 9)])
    elif name == 'chev_up':
        line([(5, 15), (12, 8), (19, 15)])
    elif name == 'chev_right':
        line([(9, 5), (16, 12), (9, 19)])
    elif name == 'x':
        line([(6, 6), (18, 18)]); line([(18, 6), (6, 18)])
    elif name == 'check':
        line([(5, 12.5), (10, 17.5), (19, 7)])
    elif name == 'plug':
        line([(9, 3), (9, 8)]); line([(15, 3), (15, 8)])
        d.rounded_rectangle([6 * u, 8 * u, 18 * u, 14 * u], radius=2 * u, fill=col)
        line([(12, 14), (12, 21)])
    elif name == 'arrow_right':
        line([(4, 12), (20, 12)], width=int(2.8 * u)); line([(13, 5), (20, 12), (13, 19)], width=int(2.8 * u))
    elif name == 'arrow_left':
        line([(20, 12), (4, 12)], width=int(2.8 * u)); line([(11, 5), (4, 12), (11, 19)], width=int(2.8 * u))
    elif name == 'home':
        line([(3.5, 12), (12, 4.5), (20.5, 12)]); line([(6, 10.5), (6, 19.5), (18, 19.5), (18, 10.5)])
    elif name == 'sun':
        d.ellipse([7.5 * u, 7.5 * u, 16.5 * u, 16.5 * u], outline=col, width=w)
        import math
        for i in range(8):
            a = math.radians(i * 45)
            line([(12 + 7.5 * math.cos(a), 12 + 7.5 * math.sin(a)), (12 + 10 * math.cos(a), 12 + 10 * math.sin(a))],
                 width=int(1.8 * u))
    elif name == 'moon':
        d.ellipse([4 * u, 4 * u, 20 * u, 20 * u], fill=col)
        d.ellipse([9 * u, 1.5 * u, 24 * u, 16.5 * u], fill=(0, 0, 0, 0))
    elif name == 'plus':
        line([(12, 5), (12, 19)], width=int(2.6 * u)); line([(5, 12), (19, 12)], width=int(2.6 * u))
    elif name == 'eye':
        d.arc([2 * u, 6 * u, 22 * u, 18 * u], start=180, end=360, fill=col, width=w)
        d.arc([2 * u, 6 * u, 22 * u, 18 * u], start=0, end=180, fill=col, width=w)
        d.ellipse([9 * u, 9 * u, 15 * u, 15 * u], fill=col)
    elif name == 'pencil':
        d.rounded_rectangle([3.5 * u, 3 * u, 15.5 * u, 21 * u], radius=2 * u, outline=col, width=int(1.7 * u))
        line([(6.5, 8), (12.5, 8)], width=int(1.5 * u)); line([(6.5, 12), (10.5, 12)], width=int(1.5 * u))
        line([(12.5, 20), (13, 17.2), (19.5, 10.8), (21.5, 12.8), (15, 19.3), (12.5, 20)], width=int(1.5 * u))
    elif name == 'sync':
        d.arc([4 * u, 4 * u, 20 * u, 20 * u], start=200, end=330, fill=col, width=w)
        d.polygon([(17.5 * u, 3 * u), (21 * u, 9 * u), (14 * u, 9 * u)], fill=col)
        d.arc([4 * u, 4 * u, 20 * u, 20 * u], start=20, end=150, fill=col, width=w)
        d.polygon([(6.5 * u, 21 * u), (3 * u, 15 * u), (10 * u, 15 * u)], fill=col)
    elif name == 'sites':
        for i in range(3):
            d.rounded_rectangle([4 * u, (4 + i * 6.2) * u, 20 * u, (8.6 + i * 6.2) * u], radius=1.6 * u, outline=col,
                                width=int(1.8 * u))
            d.ellipse([6.4 * u, (5.7 + i * 6.2) * u, 8.2 * u, (7.5 + i * 6.2) * u], fill=col)
    elif name == 'key':
        d.ellipse([3.5 * u, 6.5 * u, 11.5 * u, 14.5 * u], outline=col, width=w)
        line([(11, 12), (20, 12)]); line([(17, 12), (17, 16)]); line([(20, 12), (20, 15)])
    elif name == 'folder':
        d.rounded_rectangle([3 * u, 6 * u, 21 * u, 19 * u], radius=2.5 * u, outline=col, width=w)
        line([(3.5, 9.5), (20.5, 9.5)], width=int(1.6 * u))
    elif name == 'pause':
        d.rounded_rectangle([6 * u, 5 * u, 10 * u, 19 * u], radius=1.2 * u, fill=col)
        d.rounded_rectangle([14 * u, 5 * u, 18 * u, 19 * u], radius=1.2 * u, fill=col)
    elif name == 'play':
        d.polygon([(7 * u, 4.5 * u), (19.5 * u, 12 * u), (7 * u, 19.5 * u)], fill=col)
    elif name == 'filter':
        line([(4, 5), (20, 5), (14, 12.5), (14, 19), (10, 17), (10, 12.5), (4, 5)], width=int(1.8 * u))
    elif name == 'shield':
        line([(12, 3), (19.5, 6), (19, 13), (12, 21), (5, 13), (4.5, 6), (12, 3)], width=int(1.9 * u))
        line([(8.5, 12), (11, 14.5), (15.5, 9.5)], width=int(1.9 * u))
    elif name == 'lock':
        d.rounded_rectangle([5 * u, 10.5 * u, 19 * u, 20.5 * u], radius=2 * u, outline=col, width=w)
        d.arc([8 * u, 3.5 * u, 16 * u, 14 * u], start=180, end=360, fill=col, width=w)
    elif name == 'star':
        pts = []
        import math
        for i in range(10):
            r = 9 if i % 2 == 0 else 4
            a = -math.pi / 2 + i * math.pi / 5
            pts.append((12 + r * math.cos(a), 12.5 + r * math.sin(a)))
        line(pts + [pts[0]], width=int(1.7 * u))
    elif name == 'compare':
        d.rounded_rectangle([3 * u, 5 * u, 10.5 * u, 19 * u], radius=1.5 * u, outline=col, width=w)
        d.rounded_rectangle([13.5 * u, 5 * u, 21 * u, 19 * u], radius=1.5 * u, outline=col, width=w)
        line([(5.5, 9), (8, 9)], width=w)
        line([(16, 9), (18.5, 9)], width=w)
        line([(16, 13), (18.5, 13)], width=w)
    elif name == 'clock':
        d.ellipse([3 * u, 3 * u, 21 * u, 21 * u], outline=col, width=w)
        line([(12, 7), (12, 12), (15.5, 14)], width=w)
    elif name == 'log':
        d.rounded_rectangle([4 * u, 3 * u, 20 * u, 21 * u], radius=2 * u, outline=col, width=w)
        for y in (8, 12, 16):
            line([(7.5, y), (16.5, y)], width=int(1.6 * u))
    elif name == 'bolt':
        d.polygon([(13.5 * u, 2.5 * u), (5.5 * u, 13.5 * u), (11.5 * u, 13.5 * u), (10 * u, 21.5 * u),
                   (18.5 * u, 10 * u), (12.5 * u, 10 * u)], fill=col)
    return img.resize((size, size), Image.LANCZOS)
