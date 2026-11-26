# MadDrop

Fast FTP / FTPS / SFTP file transfer for Windows, made for game servers (7 Days to Die mods and friends).
MadDrop 3.1 is the next version of ModDrop 3.0.

## What it does

- **Fast transfers.** Up to 10 connections at once. Big downloads are split into parallel parts when
  connections are free. SFTP uses large flow-control windows, which helps on far-away servers.
- **Resume.** Transfers continue where they stopped after a drop. Unfinished jobs are offered again
  when MadDrop next starts.
- **Pause / Resume and speed limits.** There's a Pause button on every tab, plus upload and download
  limits in Settings that apply right away.
- **Right-click menus** on both panes:
  - **PC side:** upload, upload to another tab, deploy as mod, open, edit, open with, show in
    Explorer, rename, delete to the Recycle Bin, copy path, new folder, sync this folder.
  - **Server side:** download, download to…, copy to another server tab, edit in place, open with,
    preview, rename, delete, permissions (chmod), copy path, new folder, sync this folder.
- **Edit in place.**
  - A server file opens in your editor, and every save is uploaded back.
  - A pop-up asks which program to use (Notepad, Notepad++, VS Code … whatever is installed, the
    Windows default program, or any other program). Tick "Always use this" to stop being asked
    for that kind of file; Settings > Edit in place can make it ask again.
  - If Windows has no program for a file type, MadDrop falls back to Notepad. This fixes the
    "The system cannot find the file specified" error on `.xml`.
  - You can pick the editor in Settings.
- **Deploy as mod.** If the server already has that mod, MadDrop moves the old one to
  `MadDrop_Backups/<name>_<date>` (outside the Mods folder) and then uploads the new one.
- **Layout like FileZilla.** Drag the gap between the PC and server panes, or above the Transfers
  panel, to resize them. MadDrop remembers the sizes.
- **Compare folders** (Ctrl+K). Rows are coloured:
  - yellow: only on that side
  - red: size differs
  - green: newer on that side
- **Bookmarks** per server: the star button, or Ctrl+B.
- **Live log viewer.** Right-click a server file and choose *Follow live…* to follow a server log
  as it grows. Errors and warnings are coloured, and you can filter the lines.
- **Scheduled backups** of a server folder to your PC, daily or every N hours, keeping the newest
  N copies. They can also run when MadDrop is closed, through the Windows Task Scheduler.
- **Ctrl+A** selects everything in a folder (on either side); Delete then removes it.
- **Filter box** on each pane. Type part of a name, or a pattern like `*.xml`.
- **Tabs.** Connect to several servers at once and drag files from one server tab to another.
- **Security.**
  - **Server identity:** SFTP host keys and FTPS certificates are remembered the first time you
    connect. If one changes, MadDrop stops and warns you before sending anything.
  - **Logins:** SSH key logins work with OpenSSH or PEM keys and the Pageant / OpenSSH agent.
  - **FTPS:** FTPS reuses the TLS session on data connections, so strict servers such as vsftpd
    and FileZilla Server work.
  - **Passwords** are encrypted with Windows DPAPI.
- **Updates.** Use *Settings > Check for updates*, or let it check when MadDrop starts. It installs
  the newest GitHub Release, restarts, and keeps your sites and settings.

## Your data

Your data is kept in `%APPDATA%\MadDrop` (for example `C:\Users\you\AppData\Roaming\MadDrop`).
It stays there whichever folder MadDrop runs from, so a new version unzipped somewhere else
still has everything:

- `mod_uploader_profiles.json`: sites, encrypted passwords and settings. ModDrop used the same file.
- `moddrop_queue.json`: unfinished transfers.
- `maddrop_known_hosts.json`: trusted servers.
- `maddrop_backup.log`: the log of scheduled backups that ran without the window.

On first start with nothing there yet, MadDrop copies these files from the most recently used
earlier copy it finds. It looks in its own folder and the folders around it, then in Downloads,
on the Desktop and in Documents (also under OneDrive), up to three folders down. Saved passwords
come along too, because they are encrypted for your Windows account, not for a folder.

To keep everything next to `MadDrop.exe` instead (for a USB stick), put an empty file named
`portable.txt` next to it.

## Build the Windows app

Choose one of two ways.

- **GitHub (recommended).**
  1. Push this folder to a repository named `MadDrop` under your account (`MadGenius9/MadDrop`).
  2. Every push builds `MadDrop-Windows.zip`. Find it under *Actions*, then the latest run, then
     *Artifacts*.
  3. To publish an update that MadDrop finds by itself, raise `APP_VERSION` in `mod_core.py` (for
     example to `3.2`) and push to main. The build publishes it as Release `v3.2` automatically.
     Pushing a matching tag (`git tag v3.2 && git push --tags`) also works.
  4. The workflow attaches the zip to a Release. *Check for updates* looks at the newest Release.
- **Your own PC.** Install Python 3.12 from python.org, then double-click `build_windows.bat`.
  This creates `dist\MadDrop\MadDrop.exe` and `MadDrop-Windows.zip`.

Unzip `MadDrop-Windows.zip` anywhere and run `MadDrop\MadDrop.exe`. MadDrop is built as a folder,
not a single exe, because a folder starts much faster.

To run from source, use `run_windows.bat`, or `pip install -r requirements.txt` followed by
`python mod_uploader.py`.

## Tests

`tests/test_engine.py` and `tests/gui_smoke.py` run against real local servers: OpenSSH
for SFTP and pyftpdlib for FTP/FTPS. See `tests/README.md`. Run the built-in self-test against
any server with:

`MadDrop.exe --selftest SFTP host port user password report.txt`
