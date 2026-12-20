# Tests

`test_regressions.py` needs no outside servers (it starts a local FTP server) and runs in CI on
every pull request. It covers resume against older server/PC files, downloads keeping the
server's date, sync catching same-size edits, listing errors and failed date-sets:

```
python tests/test_regressions.py
```

Both test scripts talk to real servers. To set them up on Linux:

```
# SFTP: OpenSSH on 2222 with user mdtest / mdpass123 (see sshd_config in the session notes)
/usr/sbin/sshd -f sshd_config
# FTP on 2121 and FTPS on 2990 (pyftpdlib, self-signed certificate)
python tests/ftpd_testserver.py
```

Then run:

```
python tests/test_engine.py 127.0.0.1 mdtest mdpass123 2222 2121 2990 path/to/ssh_private_key
xvfb-run python tests/gui_smoke.py
```

`gui_extras.py` (compare, bookmarks, log viewer, scheduled backups) reads the SSH key for its
backup checks from `MADDROP_TEST_KEY`:

```
MADDROP_TEST_KEY=path/to/ssh_private_key xvfb-run python tests/gui_extras.py
```

`test_engine.py` checks the following:

- trust on first use and changed-key refusal (SFTP + FTPS)
- 8-connection round trips on all three protocols
- chmod
- 40 MB parallel-part downloads
- the speed limit
- pause / resume
- SSH key login

`gui_smoke.py` drives the real window:

- connect
- deploy with backup
- filter
- split panes
- pause
- edit in place
- copy between server tabs
- local rename and delete

`ftp_roundtrips.py` counts the FTP commands (network round trips) MadDrop sends per file for
uploads, re-uploads, sync, download, sync preview and delete. `--list-only` hides MLSD like older
servers; `--latency 50` adds 50 ms per reply and times each step:

```
python tests/ftp_roundtrips.py --list-only --latency 50
```

`ftp_speed.py` times uploads of many small files (and one big file) at 3, 6 and 10 connections
through `latency_proxy.py`, a relay that delays every packet like a far-away server (40 ms round
trip by default):

```
python tests/ftp_speed.py --rtt 40 --files 300
```

`gui_theme.py` checks the light/dark switch: it must not reload the file lists, must leave no
widget (shown or hidden) in the old colours, and must be quick:

```
xvfb-run python tests/gui_theme.py
```

`gui_delete.py` checks Ctrl+A (both panes, and that a text box keeps its own Ctrl+A), that
deleting on the PC never freezes the window, and that deleting on the server runs as a job with
progress (it starts its own FTP server):

```
xvfb-run python tests/gui_delete.py
```

`gui_edit.py` checks Edit in place with the "Open with" pop-up: it asks which program to use,
"Always use this" remembers it per file type, Open with… always asks, Settings can forget the
choices, and a program that will not start gives a plain error (it starts its own FTP server):

```
xvfb-run python tests/gui_edit.py
```

`gui_smoke.py` needs `serverconfig.xml` (any text) in the SFTP user's home folder for its edit check.

`gui_stress.py` starts its own FTP server and uploads 11,000 tiny files through the real window
(`--skip` runs it again in Sync mode so every file is skipped). It fails if the window ever goes
more than 0.5 s without handling events:

```
xvfb-run python tests/gui_stress.py 11000 --skip
```
