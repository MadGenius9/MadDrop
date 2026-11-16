# Changelog

## 3.1 - MadDrop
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
  - Resizable panes like FileZilla: drag the gaps, and the sizes are remembered.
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
