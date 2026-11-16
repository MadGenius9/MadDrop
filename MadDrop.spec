# PyInstaller recipe for MadDrop (Windows). Build:  pyinstaller --noconfirm MadDrop.spec
# One folder (dist\MadDrop\MadDrop.exe + _internal) - starts much faster than a one-file exe because
# nothing has to be unpacked to a temp folder on every launch.
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

datas = collect_data_files('customtkinter') + collect_data_files('tkinterdnd2')
datas += [('assets/maddrop.ico', '.'), ('assets/maddrop.png', '.')]
binaries = collect_dynamic_libs('tkinterdnd2')

a = Analysis(
    ['mod_uploader.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=['moddrop_gui', 'mad_update', 'tkinterdnd2', 'PIL._tkinter_finder', 'PIL.ImageTk'],
    excludes=['numpy', 'pandas', 'matplotlib', 'scipy', 'IPython', 'jupyter', 'pytest', 'setuptools', 'pip'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='MadDrop',
    icon='assets/maddrop.ico',
    console=False,
    upx=False,
    version='version_info.txt',
)
coll = COLLECT(exe, a.binaries, a.datas, name='MadDrop', upx=False)
