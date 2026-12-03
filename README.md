# Python LAN Drive Explorer

A Python/Flask LAN file browser with image thumbnails, gallery grid + list view,
upload/download, folder creation, rename and delete. It is a companion service:
it does **not** modify or replace your existing `pyftpdlib` FTP server.

## Requirements

- Windows 10/11
- Python 3.10+
- Same trusted private LAN for server and client computers

## Install

Open PowerShell in this folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Create your web login

```powershell
.\.venv\Scripts\python.exe setup_config.py
```

Choose a username and a strong password (at least 10 characters). This creates
`config.json` containing a password hash and session secret. Keep it private.

## Start

Launch the desktop GUI (or double-click `Start_LAN_Explorer.bat`):

```powershell
.\.venv\Scripts\python.exe app.py
```

From the GUI you can select **which drives are permitted to share** on this machine, change the port, configure or update the web login, and start/stop the server.

To run headless in the terminal instead:

```powershell
.\.venv\Scripts\python.exe app.py --cli
```

On the server PC, open `http://127.0.0.1:5000`.
On another PC, open `http://SERVER-LAN-IP:5000`, for example
`http://192.168.1.37:5000`.

Sign in with the credentials created by `setup_config.py`.

## Firewall

Allow inbound TCP port `5000` on **Private networks only** in Windows Defender
Firewall. Keep your existing FTP firewall rules and FTP server unchanged.
Do not port-forward either service on your router.

## Features

- Drive root shows detected drive letters.
- Browse folders and files.
- Thumbnail generation for JPG/JPEG, PNG, GIF, BMP, WebP, TIFF.
- Click a thumbnail to preview the original image.
- Grid and list layouts.
- Search/filter current folder.
- Upload multiple files, download individual files, and download complete folders as ZIP archives.
- Create folders, rename files/folders, delete files or empty folders.
- Upload refuses to overwrite an existing file.

## Important safety notes

- This application grants authenticated users broad read/write access to all
  detected drives, subject to the Windows account permissions of the process.
- Delete only removes files or empty folders; it does not recursively delete
  directories.
- Do not run as Administrator unless essential.
- Do not share this service on Public Wi-Fi or expose it to the internet.
- HTTP on this local service is not encrypted. Use only a trusted LAN.
- The application resolves paths and checks that resolved paths remain inside
  the selected drive. Windows ACLs remain in force.
- Very large uploads are limited to 2 GB per request by default. Change
  `MAX_CONTENT_LENGTH` in `app.py` if required.
- For production / untrusted networks, use HTTPS, a hardened WSGI server,
  rate limiting, and per-user permissions rather than the built-in Flask server.

## Existing FTP service

Continue running your existing `lan_ftp_server.py` separately on port 2121.
This web explorer runs on port 5000. Both can run at the same time.
