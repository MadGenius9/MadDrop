"""MadDrop launcher.  Run:  python mod_uploader.py   (the Windows build is MadDrop.exe)"""
import sys


def _main():
    if len(sys.argv) >= 3 and sys.argv[1] == '--make-assets':
        import moddrop_theme
        moddrop_theme.save_assets(sys.argv[2])
        print('icons written to', sys.argv[2])
        return
    if len(sys.argv) >= 3 and sys.argv[1] == '--backup':
        import mad_backup
        sys.exit(mad_backup.cli(sys.argv[2]))
    if len(sys.argv) >= 8 and sys.argv[1] == '--selftest':
        import mod_core
        sys.exit(mod_core.selftest(sys.argv[2:]))
    try:
        import moddrop_gui
    except ImportError as e:
        print('A required package is missing:', e)
        print('Run:  pip install -r requirements.txt')
        input('Press Enter to close...')
        sys.exit(1)
    moddrop_gui.main()


if __name__ == '__main__':
    _main()
