# Changelog

## 3.2.3
- **Edit in place** works on game hosts that send an error text without a reply code. Before, it
  stopped with "The system cannot find the file specified" (3.1) or "Timed out" (3.2 to 3.2.2).
- Preview and the live log viewer have the same fix.

## 3.2.2
- **The version number** is next to the MadDrop name at the top of the window, and in the title bar.

## 3.2.1
- **Update now** installs the update and restarts MadDrop without extra windows. Before, it could
  stop at an empty black window. If you have 3.1 or 3.2, install this version by hand once: download
  MadDrop-Windows.zip, close MadDrop, and unzip it over your MadDrop folder or into a new one.
- If the new files cannot be copied in, MadDrop opens the download page.

## 3.2
- **Faster FTP and FTPS:**
  - Each uploaded file needs fewer round trips.
  - Folder downloads and the sync Compare list server folders on all connections at once.
  - Sync deletes server files on all connections at once.
  - Uploads send a big file (4 MB or more) alongside the small ones, not after them.
- **Connections stay logged in** for 2 minutes after a transfer, delete or sync, and the next one
  uses them (SFTP too). They log out on Disconnect, and when the server refuses a new login.
- **Edit in place and preview:** a fix for "error_proto: The system cannot find the file specified"
  on servers that split an error message over two lines.
- **Site import** from another FTP program now puts the sites in the folder "Imported sites".

## 3.1 - MadDrop
- **Compare folders** (Compare button or Ctrl+K). Rows in both panes are coloured:
  - yellow: only on that side
  - red: size differs
  - green: newer on that side
  The middle column shows the counts.
- **Bookmarks** per server: click the star in the Server pane, or press Ctrl+B to bookmark the
  current folder.
- **Live log viewer.** Right-click a server file and choose *Follow live…*. It follows the file as
  it grows (like `tail -f`) on its own connection. 7 Days to Die `ERR` and `WRN` lines are
  coloured, and you can show all lines, warnings or errors only, or lines containing some text.
- **Scheduled backups** (clock button in the header, or right-click a server folder):
  - Copies a server folder or file to the PC daily at a set time, or every N hours.
  - Each copy goes into its own dated folder, and only the newest N copies are kept.
  - Runs while MadDrop is open. It can also run when MadDrop is closed, through the Windows Task
    Scheduler (`MadDrop.exe --backup "<name>"`).
- **Fixes:**
  - An SSH key file chosen in the Connect window is now saved with the site.
  - The hover and drop-target highlights in the file lists now show over the striped rows.
- **Renamed** ModDrop to MadDrop. It keeps the green crate icon and reads all your ModDrop sites,
  passwords and settings.
- **Right-click menus** on both panes.
  - PC side: upload, upload to another tab, deploy as mod, open, edit, open with, show in
    Explorer, rename, Recycle Bin delete, copy path, new folder, sync this folder.
  - Server side: download, download to…, copy to another tab, edit, open with, preview, rename,
    delete, permissions, copy path, new folder, sync this folder.
- **Edit in place:**
  - Text files open in Notepad++, VS Code or Notepad.
  - File types with no Windows program fall back to Notepad. This fixes "The system cannot find
    the file specified" on `.xml`.
  - Choose the editor in Settings.
- **Layout and filter:**
  - Resizable panes: drag the gaps, and the sizes are remembered.
  - Collapsing the Transfers panel gives its space back to the panes.
  - Filter box on both panes (text or `*.xml`).
- **Security:**
  - SFTP host keys and FTPS certificates are remembered on first use, and a change is reported
    loudly. Keys already in `~/.ssh/known_hosts` count as trusted.
  - SSH key login (OpenSSH/PEM, passphrase in the password box) and Pageant / OpenSSH agent keys.
  - FTPS data connections reuse the TLS session, so strict servers work.
- **Speed:**
  - Up to 10 connections.
  - Big downloads (32 MB or more) are fetched in up to 4 parallel parts when connections are idle.
  - SFTP flow-control window raised from 2 MB to 32 MB, which helps on long-distance links.
  - TCP_NODELAY on SFTP.
- **Transfer control:**
  - Pause / Resume per tab.
  - Upload and download speed limits that apply immediately.
- **Permissions (chmod)** dialog, which can also apply to everything inside a folder. SFTP and FTP
  `SITE CHMOD` are supported, and the current mode is read from the listing.
- **Deploy as mod:** the server's old copy is moved to `MadDrop_Backups/<name>_<date>` first.
- **Updates:** *Check for updates* in Settings, plus an optional check on startup. Updates come
  from GitHub Releases, install themselves and restart MadDrop.
- **Build:** built as a folder for faster startup. Windows build and release run on GitHub Actions.
