"""The real install step of "Update now", on Windows: a program without a console (pythonw, like
MadDrop.exe) hands over to the batch file and ends 3 seconds later. The new files must be copied in
after that, the new MadDrop.exe must start, and no console window may show up.

    python tests/test_update_windows.py [path of another mad_update.py folder]"""
import ctypes
import os
import subprocess
import sys
import tempfile
import time

CODE = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CSC = r'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
D = tempfile.mkdtemp(prefix='maddrop_upd_' if len(sys.argv) > 1 else 'maddrop upd 100% ')      # spaces and a percent sign, on purpose
HERE = os.path.join(D, 'Mad Drop')
NEW = os.path.join(D, 'work', 'new', 'MadDrop')
MARK = os.path.join(D, 'started.txt')
results = []


def check(name, ok, extra=''):
    results.append(bool(ok))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  ({extra})' if extra else ''), flush=True)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


def read(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return fh.read()
    except OSError:
        return ''


def console_windows():
    found = set()

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(hwnd, _):
        name = ctypes.create_unicode_buffer(200)
        title = ctypes.create_unicode_buffer(200)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), name, 200)
        if user32.IsWindowVisible(ctypes.c_void_p(hwnd)) and name.value in ('ConsoleWindowClass',
                                                                            'CASCADIA_HOSTING_WINDOW_CLASS'):
            user32.GetWindowTextW(ctypes.c_void_p(hwnd), title, 200)
            found.add((hwnd, title.value))
        return True
    user32.EnumWindows(each, None)
    return found


user32 = ctypes.windll.user32
write(os.path.join(D, 'app.cs'), 'class P { static void Main() { System.IO.File.WriteAllText(@"' + MARK + '", '
      'System.DateTime.UtcNow.Subtract(new System.DateTime(1970,1,1)).TotalSeconds.ToString('
      'System.Globalization.CultureInfo.InvariantCulture)); } }')
os.makedirs(NEW)
subprocess.run([CSC, '/nologo', '/target:winexe', '/out:' + os.path.join(NEW, 'MadDrop.exe'),
                os.path.join(D, 'app.cs')], check=True)
write(os.path.join(NEW, '_internal', 'lib.txt'), 'new')
write(os.path.join(HERE, '_internal', 'lib.txt'), 'old version')
write(os.path.join(HERE, 'MadDrop.exe'), 'old')
write(os.path.join(HERE, 'my_sites.json'), 'keep')
write(os.path.join(D, 'old_app.py'), f'''import sys, time
sys.path.insert(0, {CODE!r})
import mad_update
sys.executable = {os.path.join(HERE, 'MadDrop.exe')!r}
mad_update.install_and_restart({NEW!r})
time.sleep(3)
open({os.path.join(D, 'closed.txt')!r}, 'w').write(str(time.time()))
''')
before = console_windows()
seen = set()
subprocess.Popen([os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'), os.path.join(D, 'old_app.py')])
end = time.time() + 40
shown = set()
while time.time() < end and not read(MARK):
    for w in sorted((console_windows() - before) - shown):
        shown.add(w)
        print(f'  {40 - (end - time.time()):5.1f}s window: {w[1]}', flush=True)
    seen |= console_windows() - before
    time.sleep(0.02)
time.sleep(1)
started, closed = read(MARK), read(os.path.join(D, 'closed.txt'))
check('the new MadDrop starts by itself', started, D)
check('... after the old one has ended', started and closed and float(started) >= float(closed), (closed, started))
check('the new files are in place', read(os.path.join(HERE, '_internal', 'lib.txt')) == 'new')
check('files that are not in the update stay', read(os.path.join(HERE, 'my_sites.json')) == 'keep')
check('no console window shows up', not seen, sorted(t for _h, t in seen))
if not started:
    print(subprocess.run('tasklist /V /FI "IMAGENAME ne svchost.exe" | findstr /I "cmd find tasklist timeout"', shell=True,
                         capture_output=True, text=True).stdout)
    if len(sys.argv) > 1:
        subprocess.run('taskkill /F /IM find.exe', shell=True)
        time.sleep(12)
        print('after closing the find window: started =', bool(read(MARK)), ' files =',
              read(os.path.join(HERE, '_internal', 'lib.txt')))
print(f'{sum(results)}/{len(results)} passed')
sys.exit(0 if all(results) else 1)
