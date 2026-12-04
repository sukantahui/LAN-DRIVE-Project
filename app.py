from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import ipaddress
import json
import mimetypes
import os
import posixpath
import secrets
import shutil
import socket
import stat as stat_module
import sys
import tempfile
import threading
import time
import zipfile
from functools import wraps
from pathlib import Path
from typing import Optional

from flask import (
    Flask, abort, flash, jsonify, make_response, redirect, render_template,
    request, send_file, session, url_for
)
from werkzeug.security import check_password_hash, generate_password_hash

BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "config.json"
APP_DEVELOPER = "Sukanta Hui"
APP_ORGANIZATION = "Coder & AccoTax"
THUMB_CACHE_DIR = Path(tempfile.gettempdir()) / "lan_drive_explorer_thumbs"
THUMB_CACHE_MAX_FILES = 2000
THUMB_CACHE_PRUNE_TARGET = 1500
_THUMB_CACHE_LOCK = threading.Lock()
_THUMB_MISS_COUNT = 0

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".webm", ".m4v"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}
PDF_EXTENSIONS = {".pdf"}
TEXT_EXTENSIONS = {
    ".txt", ".md", ".csv", ".log", ".py", ".json", ".xml", ".html", ".css", ".js",
    ".ini", ".cfg", ".yaml", ".yml", ".bat", ".ps1", ".sql",
}
MEDIA_MIME_FALLBACKS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".wmv": "video/x-ms-wmv",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".pdf": "application/pdf",
}
MAX_TEXT_PREVIEW_BYTES = 512 * 1024
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB per request; adjust if needed
TEMP_ZIP_PREFIX = "lan_drive_download_"
TEMP_ZIP_MIN_FREE_BYTES = 256 * 1024 * 1024
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WINDOWS_INVALID_CHARS = set('<>:"/\\|?*')
_RFC1918_NETS = (
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("10.0.0.0/8"),
)

LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300
LOGIN_LOCKOUT_SECONDS = 60
_LOGIN_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}
_LOCKED_UNTIL: dict[str, float] = {}

_CONFIG_LOCK = threading.RLock()
_DRIVES_LOCK = threading.Lock()
_DRIVES_CACHE: tuple[float, dict[str, Path]] = (0.0, {})
_DRIVES_TTL_SECONDS = 2.0


def discover_drives(*, force_refresh: bool = False) -> dict[str, Path]:
    global _DRIVES_CACHE
    now = time.monotonic()
    with _DRIVES_LOCK:
        cached_at, cached = _DRIVES_CACHE
        if not force_refresh and cached and (now - cached_at) < _DRIVES_TTL_SECONDS:
            return dict(cached)
    found: dict[str, Path] = {}
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = Path(f"{letter}:\\")
            try:
                if root.is_dir():
                    found[letter] = root.resolve()
            except OSError:
                continue
    else:
        found["ROOT"] = Path("/").resolve()
    with _DRIVES_LOCK:
        _DRIVES_CACHE = (time.monotonic(), dict(found))
    return found


def default_disallowed_drives() -> list[str]:
    """Disallow the Windows OS system drive (e.g. C:) by default."""
    if os.name == "nt":
        sys_drive = os.environ.get("SystemDrive", "C:").strip()
        if sys_drive and sys_drive[0].isalpha():
            return [sys_drive[0].upper()]
        return ["C"]
    return []


def _normalize_drive_list(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return sorted({str(d).upper() for d in values if str(d).strip()})


def _resolve_drive_lists(config_data: dict, detected_keys: set[str]) -> tuple[list[str], list[str]]:
    has_allowed = isinstance(config_data.get("allowed_drives"), list)
    has_disallowed = isinstance(config_data.get("disallowed_drives"), list)

    if not has_allowed and not has_disallowed:
        disallowed = sorted((set(default_disallowed_drives()) & detected_keys) or set(default_disallowed_drives()))
        allowed = sorted(detected_keys - set(disallowed))
        return allowed, disallowed

    if has_allowed and not has_disallowed:
        allowed_set = set(_normalize_drive_list(config_data.get("allowed_drives")))
        disallowed = sorted(detected_keys - allowed_set)
        allowed = sorted(allowed_set - set(disallowed))
        return allowed, disallowed

    if has_disallowed and not has_allowed:
        disallowed_set = set(_normalize_drive_list(config_data.get("disallowed_drives")))
        allowed = sorted(detected_keys - disallowed_set)
        return allowed, sorted(disallowed_set)

    disallowed_set = set(_normalize_drive_list(config_data.get("disallowed_drives")))
    allowed_set = set(_normalize_drive_list(config_data.get("allowed_drives"))) - disallowed_set
    return sorted(allowed_set), sorted(disallowed_set)


def load_config(*, required: bool = False) -> Optional[dict]:
    if not CONFIG_FILE.exists():
        if required:
            raise RuntimeError(
                "config.json is missing. Run setup_config.py or configure login in the GUI first."
            )
        return None
    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    required_keys = {"username", "password_hash", "secret_key"}
    if not required_keys.issubset(data):
        if required:
            raise RuntimeError("config.json is incomplete. Run setup_config.py again.")
        return None
    config_dirty = False
    if not data.get("admin_session_token"):
        data["admin_session_token"] = secrets.token_urlsafe(24)
        config_dirty = True
    if isinstance(data.get("users"), list):
        for entry in data["users"]:
            if isinstance(entry, dict) and entry.get("username") and not entry.get("session_token"):
                entry["session_token"] = secrets.token_urlsafe(24)
                config_dirty = True
    if not isinstance(data.get("allowed_drives"), list) or not isinstance(data.get("disallowed_drives"), list):
        detected_keys = set(discover_drives().keys())
        allowed, disallowed = _resolve_drive_lists(data, detected_keys)
        data["allowed_drives"] = allowed
        data["disallowed_drives"] = disallowed
        config_dirty = True
    if not isinstance(data.get("auto_start"), bool):
        data["auto_start"] = True
        config_dirty = True
    if config_dirty:
        try:
            _write_config(data)
        except OSError:
            pass
    return data


def _write_config(data: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


CONFIG: Optional[dict] = load_config(required=False)

# Windows registry can map .js/.css to text/plain, which browsers block under
# X-Content-Type-Options: nosniff.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")

app = Flask(
    __name__,
    template_folder=str(BUNDLE_DIR / "templates"),
    static_folder=str(BUNDLE_DIR / "static"),
)
app.secret_key = CONFIG["secret_key"] if CONFIG else secrets.token_urlsafe(48)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
)


def reload_config(*, required: bool = False) -> Optional[dict]:
    global CONFIG
    with _CONFIG_LOCK:
        CONFIG = load_config(required=required)
        if CONFIG:
            app.secret_key = CONFIG["secret_key"]
        return CONFIG


def get_config() -> Optional[dict]:
    with _CONFIG_LOCK:
        return dict(CONFIG) if CONFIG else None


def save_credentials(
    username: str,
    password: str,
    *,
    allowed_drives: Optional[list[str]] = None,
    disallowed_drives: Optional[list[str]] = None,
    port: Optional[int] = None,
) -> dict:
    global CONFIG
    username = username.strip()
    if not username:
        raise ValueError("Username cannot be empty.")
    if len(password) < 10:
        raise ValueError("Use a password with at least 10 characters.")
    with _CONFIG_LOCK:
        existing = load_config(required=False) or {}
        secret_key = existing.get("secret_key") or secrets.token_urlsafe(48)
        updated = dict(existing)
        updated.update({
            "username": username,
            "password_hash": generate_password_hash(password),
            "secret_key": secret_key,
            "admin_session_token": secrets.token_urlsafe(24),
        })
        # Ensure no normal user collides with the admin username.
        if isinstance(updated.get("users"), list):
            updated["users"] = [
                u for u in updated["users"]
                if isinstance(u, dict) and u.get("username", "").casefold() != username.casefold()
            ]
        else:
            updated["users"] = []
        detected_keys = set(discover_drives(force_refresh=True).keys())
        if allowed_drives is not None:
            allowed_set = set(_normalize_drive_list(allowed_drives))
            if disallowed_drives is not None:
                disallowed_set = set(_normalize_drive_list(disallowed_drives)) - allowed_set
            else:
                prev_disallowed = set(_normalize_drive_list(existing.get("disallowed_drives")))
                disallowed_set = (detected_keys - allowed_set) | (prev_disallowed - allowed_set)
            updated["allowed_drives"] = sorted(allowed_set)
            updated["disallowed_drives"] = sorted(disallowed_set)
        else:
            allowed, disallowed = _resolve_drive_lists(updated, detected_keys)
            updated["allowed_drives"] = allowed
            updated["disallowed_drives"] = disallowed
        if port is not None:
            updated["port"] = int(port)
        if not isinstance(updated.get("auto_start"), bool):
            updated["auto_start"] = True
        _write_config(updated)
        CONFIG = updated
        app.secret_key = secret_key
        return dict(CONFIG)


def get_configured_port(default: int = 5000) -> int:
    with _CONFIG_LOCK:
        if CONFIG and isinstance(CONFIG.get("port"), int) and 1 <= CONFIG["port"] <= 65535:
            return CONFIG["port"]
    return default


def set_configured_port(port: int) -> None:
    if not (1 <= port <= 65535):
        raise ValueError("Port must be between 1 and 65535.")
    with _CONFIG_LOCK:
        if CONFIG is not None:
            CONFIG["port"] = int(port)
            _write_config(CONFIG)


def is_read_only() -> bool:
    with _CONFIG_LOCK:
        return bool(CONFIG and CONFIG.get("read_only", False))


def set_read_only(enabled: bool, *, persist: bool = True) -> bool:
    with _CONFIG_LOCK:
        if CONFIG is not None:
            CONFIG["read_only"] = bool(enabled)
            if persist:
                _write_config(CONFIG)
        return bool(enabled)


def is_auto_start() -> bool:
    with _CONFIG_LOCK:
        if CONFIG is None:
            return True
        return bool(CONFIG.get("auto_start", True))


def set_auto_start(enabled: bool, *, persist: bool = True) -> bool:
    with _CONFIG_LOCK:
        if CONFIG is not None:
            CONFIG["auto_start"] = bool(enabled)
            if persist:
                _write_config(CONFIG)
        return bool(enabled)


def list_normal_users() -> list[dict]:
    with _CONFIG_LOCK:
        if not CONFIG or not isinstance(CONFIG.get("users"), list):
            return []
        return [
            {"username": u["username"], "role": "user"}
            for u in CONFIG["users"]
            if isinstance(u, dict) and u.get("username") and u.get("role") != "admin"
        ]


def list_all_users() -> list[dict]:
    with _CONFIG_LOCK:
        if not CONFIG:
            return []
        accounts = [{"username": CONFIG["username"], "role": "admin", "primary": True}]
        for u in CONFIG.get("users") or []:
            if isinstance(u, dict) and u.get("username"):
                accounts.append({
                    "username": u["username"],
                    "role": "admin" if u.get("role") == "admin" else "user",
                    "primary": False,
                })
        return accounts


def add_or_update_user(username: str, password: str, role: str = "user") -> list[dict]:
    username = username.strip()
    normalized_role = "admin" if str(role).lower() == "admin" else "user"
    if not username:
        raise ValueError("Username cannot be empty.")
    if len(password) < 10:
        raise ValueError("Use a password with at least 10 characters.")
    with _CONFIG_LOCK:
        if CONFIG is None:
            raise RuntimeError("Configure the admin login first.")
        if username.casefold() == CONFIG["username"].casefold():
            if normalized_role != "admin":
                raise ValueError("The primary admin account cannot be downgraded to normal user.")
            CONFIG["password_hash"] = generate_password_hash(password)
            CONFIG["admin_session_token"] = secrets.token_urlsafe(24)
            _write_config(CONFIG)
            return list_all_users()
        users = list(CONFIG.get("users") or [])
        pw_hash = generate_password_hash(password)
        sess_token = secrets.token_urlsafe(24)
        replaced = False
        new_users = []
        for entry in users:
            if not isinstance(entry, dict) or not entry.get("username"):
                continue
            if entry["username"].casefold() == username.casefold():
                new_users.append({
                    "username": username,
                    "password_hash": pw_hash,
                    "role": normalized_role,
                    "session_token": sess_token,
                })
                replaced = True
            else:
                new_users.append(entry)
        if not replaced:
            new_users.append({
                "username": username,
                "password_hash": pw_hash,
                "role": normalized_role,
                "session_token": sess_token,
            })
        CONFIG["users"] = new_users
        _write_config(CONFIG)
        return list_all_users()


def add_or_update_normal_user(username: str, password: str) -> list[dict]:
    with _CONFIG_LOCK:
        if CONFIG is not None and username.strip().casefold() == CONFIG["username"].casefold():
            raise ValueError("Cannot use the admin username for a normal user.")
    add_or_update_user(username, password, role="user")
    return list_normal_users()


def remove_normal_user(username: str) -> list[dict]:
    with _CONFIG_LOCK:
        if CONFIG is None:
            return []
        if username.strip().casefold() == CONFIG["username"].casefold():
            raise ValueError("Cannot remove the primary admin account.")
        users = CONFIG.get("users") or []
        CONFIG["users"] = [
            u for u in users
            if isinstance(u, dict) and u.get("username", "").casefold() != username.casefold()
        ]
        _write_config(CONFIG)
        return list_normal_users()


def authenticate_user(username: str, password: str) -> Optional[tuple[str, str, str]]:
    cfg = get_config()
    if not cfg:
        return None
    if secrets.compare_digest(username, cfg["username"]) and check_password_hash(cfg["password_hash"], password):
        return cfg["username"], "admin", str(cfg.get("admin_session_token", ""))
    for entry in cfg.get("users") or []:
        if not isinstance(entry, dict):
            continue
        uname = str(entry.get("username", ""))
        pw_hash = str(entry.get("password_hash", ""))
        if uname and pw_hash and secrets.compare_digest(username, uname) and check_password_hash(pw_hash, password):
            role = "admin" if entry.get("role") == "admin" else "user"
            return uname, role, str(entry.get("session_token", ""))
    return None


def _is_session_valid() -> bool:
    if not session.get("authenticated"):
        return False
    cfg = get_config()
    if not cfg:
        return False
    uname = str(session.get("username") or "")
    s_token = str(session.get("session_token") or "")
    s_role = "admin" if session.get("role") == "admin" else "user"
    if not uname or not s_token:
        return False
    if secrets.compare_digest(uname, cfg["username"]):
        expected = str(cfg.get("admin_session_token") or "")
        return s_role == "admin" and bool(expected) and secrets.compare_digest(s_token, expected)
    for entry in cfg.get("users") or []:
        if not isinstance(entry, dict):
            continue
        entry_name = str(entry.get("username") or "")
        if entry_name and secrets.compare_digest(uname, entry_name):
            entry_role = "admin" if entry.get("role") == "admin" else "user"
            expected = str(entry.get("session_token") or "")
            return entry_role == s_role and bool(expected) and secrets.compare_digest(s_token, expected)
    return False


def current_role() -> str:
    return "admin" if session.get("role") == "admin" else "user"


def is_admin() -> bool:
    return bool(session.get("authenticated")) and current_role() == "admin"


def can_write() -> bool:
    return is_admin() and not is_read_only()


def _windows_volume_label(root: Path) -> str:
    if os.name != "nt":
        return "System"
    try:
        buf = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            str(root), buf, len(buf), None, None, None, None, 0
        )
        return buf.value.strip() if ok else ""
    except OSError:
        return ""


def get_drive_details(*, force_refresh: bool = False) -> list[dict]:
    detected = discover_drives(force_refresh=force_refresh)
    details = []
    for letter in sorted(detected):
        root = detected[letter]
        total = free = 0
        try:
            usage = shutil.disk_usage(root)
            total, free = usage.total, usage.free
        except OSError:
            pass
        details.append({
            "letter": letter,
            "root": str(root),
            "label": _windows_volume_label(root),
            "total_bytes": total,
            "free_bytes": free,
        })
    return details


def get_allowed_drive_letters() -> Optional[list[str]]:
    """Return configured allowed drive letters (excluding any disallowed drives)."""
    with _CONFIG_LOCK:
        if CONFIG is None:
            return None
        allowed = CONFIG.get("allowed_drives")
        disallowed_set = set(_normalize_drive_list(CONFIG.get("disallowed_drives")))
        if isinstance(allowed, list):
            return sorted(set(_normalize_drive_list(allowed)) - disallowed_set)
        return None


def get_disallowed_drive_letters() -> list[str]:
    """Return configured disallowed drive letters, defaulting to the system drive."""
    with _CONFIG_LOCK:
        if CONFIG is None:
            return default_disallowed_drives()
        if isinstance(CONFIG.get("disallowed_drives"), list):
            return _normalize_drive_list(CONFIG.get("disallowed_drives"))
        return default_disallowed_drives()


def get_allowed_drives(*, force_refresh: bool = False) -> dict[str, Path]:
    detected = discover_drives(force_refresh=force_refresh)
    allowed_letters = get_allowed_drive_letters()
    disallowed_set = set(get_disallowed_drive_letters())
    if allowed_letters is None:
        return {letter: root for letter, root in detected.items() if letter not in disallowed_set}
    allowed_set = set(allowed_letters) - disallowed_set
    return {letter: root for letter, root in detected.items() if letter in allowed_set}


def set_allowed_drives(letters: list[str], *, persist: bool = True) -> dict[str, Path]:
    detected_keys = set(discover_drives(force_refresh=True).keys())
    allowed_set = set(_normalize_drive_list(letters))
    with _CONFIG_LOCK:
        if CONFIG is not None:
            existing_disallowed = set(_normalize_drive_list(CONFIG.get("disallowed_drives")))
            disallowed_set = (detected_keys - allowed_set) | (existing_disallowed - allowed_set)
            CONFIG["allowed_drives"] = sorted(allowed_set)
            CONFIG["disallowed_drives"] = sorted(disallowed_set)
            if persist:
                _write_config(CONFIG)
    return get_allowed_drives(force_refresh=True)

def _is_rfc1918_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in _RFC1918_NETS)


def get_client_ip() -> str:
    route_ip: Optional[str] = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 80))
            route_ip = s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        route_ip = None

    if route_ip and _is_rfc1918_ipv4(route_ip):
        return route_ip

    # Fall back to local host RFC 1918 addresses when a VPN or virtual adapter owns the default route.
    candidates: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if _is_rfc1918_ipv4(addr) and addr not in candidates:
                candidates.append(addr)
    except OSError:
        pass

    for net in _RFC1918_NETS:
        for addr in candidates:
            if ipaddress.IPv4Address(addr) in net:
                return addr
    return route_ip or "127.0.0.1"

def csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token

app.jinja_env.globals["csrf_token"] = csrf_token

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _is_session_valid():
            session.clear()
            wants_html = "text/html" in (request.headers.get("Accept") or "")
            if request.path.startswith("/api/") and not wants_html:
                return jsonify(error="Authentication required"), 401
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper

def verify_csrf():
    supplied = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
    expected = session.get("_csrf")
    if not supplied or not expected or not secrets.compare_digest(supplied, expected):
        abort(400, description="Invalid or expired security token. Refresh the page and try again.")

def normalize_virtual(raw: str) -> str:
    raw = (raw or "/").replace("\\", "/").strip()
    # Accept drive notation such as G:\Folder and G:/Folder.
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
        letter, tail = raw[0].upper(), raw[2:].lstrip("/")
        raw = "/" + letter + ("/" + tail if tail else "")
    elif len(raw) >= 3 and raw[0] == "/" and raw[1].isalpha() and raw[2] == ":":
        letter, tail = raw[1].upper(), raw[3:].lstrip("/")
        raw = "/" + letter + ("/" + tail if tail else "")
    if not raw.startswith("/"):
        raw = "/" + raw
    normalized = posixpath.normpath(raw)
    return "/" if normalized == "." else normalized

def resolve_virtual(raw: str, *, must_exist: bool = False) -> tuple[str, Path]:
    """Resolve /G/folder/file to a physical path without allowing drive escape."""
    virtual = normalize_virtual(raw)
    parts = [p for p in virtual.split("/") if p]
    if not parts:
        raise ValueError("Select a drive or folder.")
    drive = parts[0].upper()
    drives = get_allowed_drives()
    if drive not in drives:
        raise ValueError(f"Drive '{drive}' is not permitted or not available.")
    root = drives[drive]
    candidate = root.joinpath(*parts[1:])
    # resolve() follows symlinks/junctions so a link cannot escape the shared drive.
    resolved = candidate.resolve(strict=must_exist)
    try:
        if os.path.commonpath([str(root), str(resolved)]).casefold() != str(root).casefold():
            raise ValueError("Access outside the selected drive is blocked.")
    except ValueError:
        raise ValueError("Access outside the selected drive is blocked.")
    if must_exist and not resolved.exists():
        raise FileNotFoundError("The requested item does not exist.")
    return virtual, resolved

def virtual_from_physical(path: Path) -> str:
    resolved = path.resolve()
    for letter, root in get_allowed_drives().items():
        try:
            rel = os.path.relpath(str(resolved), str(root))
            if rel == ".":
                return f"/{letter}"
            if os.path.commonpath([str(root), str(resolved)]).casefold() == str(root).casefold():
                return f"/{letter}/" + rel.replace(os.sep, "/")
        except ValueError:
            continue
    return "/"

def _classify_item(name: str, is_dir: bool, size: int, modified: float, virtual_path: str) -> dict:
    suffix = Path(name).suffix.lower() if not is_dir else ""
    if is_dir:
        kind = "folder"
    elif suffix in IMAGE_EXTENSIONS:
        kind = "image"
    elif suffix in VIDEO_EXTENSIONS:
        kind = "video"
    elif suffix in AUDIO_EXTENSIONS:
        kind = "audio"
    elif suffix in PDF_EXTENSIONS:
        kind = "pdf"
    elif suffix in TEXT_EXTENSIONS:
        kind = "text"
    else:
        kind = "file"
    return {
        "name": name,
        "path": virtual_path,
        "kind": kind,
        "extension": suffix,
        "size": size,
        "modified": modified,
        "is_dir": is_dir,
    }


def _is_reparse_entry(entry: os.DirEntry[str], st: os.stat_result) -> bool:
    if entry.is_symlink():
        return True
    reparse_flag = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (getattr(st, "st_file_attributes", 0) & reparse_flag))


def file_info(path: Path) -> dict:
    stat = path.stat()
    return _classify_item(
        name=path.name,
        is_dir=path.is_dir(),
        size=stat.st_size,
        modified=stat.st_mtime,
        virtual_path=virtual_from_physical(path),
    )

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "same-origin"
    if "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    app.logger.info(
        "%s  %s %s -> %s",
        request.remote_addr or "-",
        request.method,
        request.full_path.rstrip("?"),
        response.status_code,
    )
    return response


def _login_retry_after(addr: str) -> int:
    now = time.monotonic()
    with _LOGIN_LOCK:
        until = _LOCKED_UNTIL.get(addr, 0.0)
        if until > now:
            return max(1, int(until - now))
        _LOCKED_UNTIL.pop(addr, None)
        return 0


def _record_login_failure(addr: str) -> int:
    now = time.monotonic()
    with _LOGIN_LOCK:
        attempts = [t for t in _FAILED_LOGINS.get(addr, []) if (now - t) < LOGIN_WINDOW_SECONDS]
        attempts.append(now)
        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            _FAILED_LOGINS.pop(addr, None)
            _LOCKED_UNTIL[addr] = now + LOGIN_LOCKOUT_SECONDS
            return LOGIN_LOCKOUT_SECONDS
        _FAILED_LOGINS[addr] = attempts
        return 0


def _clear_login_failures(addr: str) -> None:
    with _LOGIN_LOCK:
        _FAILED_LOGINS.pop(addr, None)
        _LOCKED_UNTIL.pop(addr, None)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        verify_csrf()
        addr = request.remote_addr or "unknown"
        retry_after = _login_retry_after(addr)
        if retry_after > 0:
            flash(f"Too many failed login attempts. Try again in {retry_after} seconds.", "error")
            return render_template("login.html"), 429
        cfg = get_config()
        if not cfg:
            flash("Server login is not configured yet.", "error")
            return render_template("login.html"), 503
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        matched = authenticate_user(username, password)
        if matched is not None:
            auth_user, auth_role, auth_token = matched
            _clear_login_failures(addr)
            session.clear()
            session["authenticated"] = True
            session["username"] = auth_user
            session["role"] = auth_role
            session["session_token"] = auth_token
            session["_csrf"] = secrets.token_urlsafe(32)
            return redirect(url_for("index"))
        locked_for = _record_login_failure(addr)
        if locked_for > 0:
            flash(f"Too many failed login attempts. Try again in {locked_for} seconds.", "error")
            return render_template("login.html"), 429
        flash("Incorrect username or password.", "error")
    return render_template("login.html")

@app.post("/logout")
@login_required
def logout():
    verify_csrf()
    session.clear()
    return redirect(url_for("login"))

@app.get("/")
@login_required
def index():
    server_port = request.environ.get("SERVER_PORT") or get_configured_port()
    return render_template(
        "index.html",
        drives=sorted(get_allowed_drives().keys()),
        server_ip=get_client_ip(),
        server_port=server_port,
        username=session.get("username", ""),
        role=current_role(),
        is_admin=is_admin(),
        can_write=can_write(),
        read_only=is_read_only(),
    )

@app.get("/api/list")
@login_required
def api_list():
    raw = request.args.get("path", "/")
    virtual = normalize_virtual(raw)
    parts = [p for p in virtual.split("/") if p]
    if not parts:
        allowed_set = set(get_allowed_drives().keys())
        drive_items = []
        for d in get_drive_details():
            if d["letter"] in allowed_set:
                drive_items.append({
                    "name": f"{d['letter']}:",
                    "path": f"/{d['letter']}",
                    "kind": "drive",
                    "is_dir": True,
                    "label": d["label"],
                    "total_bytes": d["total_bytes"],
                    "free_bytes": d["free_bytes"],
                })
        return jsonify(
            path="/",
            parent=None,
            read_only=is_read_only(),
            role=current_role(),
            is_admin=is_admin(),
            can_write=can_write(),
            items=drive_items,
        )
    try:
        virtual, folder = resolve_virtual(virtual, must_exist=True)
        if not folder.is_dir():
            return jsonify(error="Not a folder"), 400
        drive = parts[0].upper()
        root = get_allowed_drives()[drive]
        base_virtual = virtual.rstrip("/")
        items = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if _is_reparse_entry(entry, st):
                            # Resolve symlinks/junctions and block escapes outside the selected drive.
                            resolved = Path(entry.path).resolve(strict=True)
                            if os.path.commonpath([str(root), str(resolved)]).casefold() != str(root).casefold():
                                continue
                            target_st = resolved.stat()
                            rel = os.path.relpath(str(resolved), str(root))
                            item_virtual = f"/{drive}" if rel == "." else f"/{drive}/" + rel.replace(os.sep, "/")
                            items.append(_classify_item(
                                name=entry.name,
                                is_dir=resolved.is_dir(),
                                size=target_st.st_size,
                                modified=target_st.st_mtime,
                                virtual_path=item_virtual,
                            ))
                        else:
                            items.append(_classify_item(
                                name=entry.name,
                                is_dir=entry.is_dir(follow_symlinks=False),
                                size=st.st_size,
                                modified=st.st_mtime,
                                virtual_path=f"{base_virtual}/{entry.name}",
                            ))
                    except (OSError, ValueError, PermissionError):
                        continue
        except PermissionError:
            return jsonify(error="Windows denied access to this folder."), 403
        items.sort(key=lambda x: (not x["is_dir"], x["name"].casefold()))
        parent = posixpath.dirname(virtual.rstrip("/")) or "/"
        if virtual == "/":
            parent = None
        return jsonify(
            path=virtual,
            parent=parent,
            read_only=is_read_only(),
            role=current_role(),
            is_admin=is_admin(),
            can_write=can_write(),
            items=items,
        )
    except FileNotFoundError:
        return jsonify(error="Folder not found."), 404
    except PermissionError:
        return jsonify(error="Windows denied access to this folder."), 403
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


def _prune_thumb_cache() -> None:
    try:
        entries = []
        with os.scandir(THUMB_CACHE_DIR) as it:
            for entry in it:
                if entry.name.endswith(".jpg") and entry.is_file(follow_symlinks=False):
                    try:
                        entries.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
                    except OSError:
                        continue
        if len(entries) <= THUMB_CACHE_MAX_FILES:
            return
        entries.sort(key=lambda item: item[0])
        for _, victim in entries[:len(entries) - THUMB_CACHE_PRUNE_TARGET]:
            try:
                os.unlink(victim)
            except OSError:
                continue
    except OSError:
        pass


def _render_thumbnail_jpeg(path: Path) -> bytes:
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as src:
            image = ImageOps.exif_transpose(src)
            image.thumbnail((360, 260), Image.Resampling.LANCZOS)
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGBA", rgba.size, (11, 20, 35, 255))
                background.alpha_composite(rgba)
                image = background.convert("RGB")
            elif image.mode != "RGB":
                image = image.convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=82, optimize=True)
            return buffer.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError("Image exceeds maximum allowed dimensions.") from exc


@app.get("/api/thumbnail")
@login_required
def thumbnail():
    global _THUMB_MISS_COUNT
    raw = request.args.get("path", "")
    try:
        _, path = resolve_virtual(raw, must_exist=True)
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
            abort(404)

        st = path.stat()
        digest = hashlib.sha256(
            f"{str(path).casefold()}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")
        ).hexdigest()
        etag = f'"{digest}"'

        if request.if_none_match.contains(digest):
            resp = make_response("", 304)
            resp.headers["ETag"] = etag
            resp.headers["Cache-Control"] = "private, max-age=300"
            return resp

        cache_file = THUMB_CACHE_DIR / f"{digest}.jpg"
        if cache_file.is_file():
            resp = send_file(cache_file, mimetype="image/jpeg", download_name="thumbnail.jpg")
            resp.headers["ETag"] = etag
            resp.headers["Cache-Control"] = "private, max-age=300"
            return resp

        jpeg_bytes = _render_thumbnail_jpeg(path)

        try:
            THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix="thumb_", suffix=".tmp", dir=THUMB_CACHE_DIR)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(jpeg_bytes)
                os.replace(tmp_name, cache_file)
            except OSError:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            with _THUMB_CACHE_LOCK:
                _THUMB_MISS_COUNT += 1
                should_prune = (_THUMB_MISS_COUNT % 100 == 0)
            if should_prune:
                _prune_thumb_cache()
        except OSError:
            pass

        resp = send_file(io.BytesIO(jpeg_bytes), mimetype="image/jpeg", download_name="thumbnail.jpg")
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp
    except (OSError, ValueError):
        abort(404)

@app.get("/api/preview")
@login_required
def preview():
    try:
        _, path = resolve_virtual(request.args.get("path", ""), must_exist=True)
        if not path.is_file():
            abort(404)
        suffix = path.suffix.lower()
        mime, _ = mimetypes.guess_type(path.name)
        if not mime or suffix in MEDIA_MIME_FALLBACKS:
            mime = MEDIA_MIME_FALLBACKS.get(suffix, mime)
        if mime and (
            mime.startswith("image/")
            or mime.startswith("video/")
            or mime.startswith("audio/")
            or mime == "application/pdf"
        ):
            return send_file(path, mimetype=mime, as_attachment=False, conditional=True)
        abort(415)
    except (OSError, ValueError):
        abort(404)


@app.get("/api/preview_text")
@login_required
def preview_text():
    try:
        _, path = resolve_virtual(request.args.get("path", ""), must_exist=True)
        if not path.is_file():
            return jsonify(error="File not found."), 404
        if path.suffix.lower() not in TEXT_EXTENSIONS:
            return jsonify(error="Preview not supported for this file type."), 415
        total_size = path.stat().st_size
        with open(path, "rb") as handle:
            chunk = handle.read(MAX_TEXT_PREVIEW_BYTES + 1)
        truncated = len(chunk) > MAX_TEXT_PREVIEW_BYTES
        if truncated:
            chunk = chunk[:MAX_TEXT_PREVIEW_BYTES]
        text = chunk.decode("utf-8", errors="replace")
        return jsonify(name=path.name, size=total_size, truncated=truncated, content=text)
    except PermissionError:
        return jsonify(error="Windows denied access to this file."), 403
    except (OSError, ValueError) as exc:
        return jsonify(error=str(exc)), 400


def _add_folder_to_zip(archive: zipfile.ZipFile, folder_path: Path, archive_prefix: str, root: Path) -> None:
    for current_root, dirnames, filenames in os.walk(folder_path, topdown=True, followlinks=False):
        current_path = Path(current_root)

        safe_dirs = []
        for dirname in dirnames:
            candidate = current_path / dirname
            try:
                st = candidate.lstat()
                if candidate.is_symlink() or (
                    getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    and (getattr(st, "st_file_attributes", 0) & stat_module.FILE_ATTRIBUTE_REPARSE_POINT)
                ):
                    continue
                resolved = candidate.resolve(strict=True)
                if os.path.commonpath([str(root), str(resolved)]).casefold() != str(root).casefold():
                    continue
                safe_dirs.append(dirname)
            except (OSError, ValueError):
                continue
        dirnames[:] = safe_dirs

        relative_dir = current_path.relative_to(folder_path)
        try:
            is_empty_dir = relative_dir != Path(".") and not any(current_path.iterdir())
        except OSError:
            is_empty_dir = False
        if is_empty_dir:
            archive.write(current_path, (Path(archive_prefix) / relative_dir).as_posix() + "/")

        for filename in filenames:
            candidate = current_path / filename
            try:
                st = candidate.lstat()
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if (
                    getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    and (getattr(st, "st_file_attributes", 0) & stat_module.FILE_ATTRIBUTE_REPARSE_POINT)
                ):
                    resolved = candidate.resolve(strict=True)
                    if os.path.commonpath([str(root), str(resolved)]).casefold() != str(root).casefold():
                        continue
                else:
                    resolved = candidate
                relative_file = candidate.relative_to(folder_path)
                archive.write(resolved, (Path(archive_prefix) / relative_file).as_posix())
            except (OSError, ValueError):
                continue


def _cleanup_orphaned_temp_zips(max_age_seconds: float = 0.0) -> None:
    temp_dir = Path(tempfile.gettempdir())
    now = time.time()
    try:
        with os.scandir(temp_dir) as it:
            for entry in it:
                if (
                    entry.name.startswith(TEMP_ZIP_PREFIX)
                    and entry.name.endswith(".zip")
                    and entry.is_file(follow_symlinks=False)
                ):
                    try:
                        if max_age_seconds <= 0.0 or (now - entry.stat(follow_symlinks=False).st_mtime) >= max_age_seconds:
                            os.unlink(entry.path)
                    except OSError:
                        continue
    except OSError:
        pass


def _create_temp_zip_path() -> Path:
    temp_dir = Path(tempfile.gettempdir())
    try:
        free_bytes = shutil.disk_usage(temp_dir).free
        if free_bytes < TEMP_ZIP_MIN_FREE_BYTES:
            raise OSError("Insufficient free space in system temporary folder to build ZIP archive.")
    except OSError:
        raise
    temp_file = tempfile.NamedTemporaryFile(prefix=TEMP_ZIP_PREFIX, suffix=".zip", dir=temp_dir, delete=False)
    temp_path = Path(temp_file.name)
    temp_file.close()
    return temp_path


def _send_temp_zip(temp_zip: Path, download_name: str):
    response = send_file(
        temp_zip,
        as_attachment=True,
        download_name=download_name,
        mimetype="application/zip",
        conditional=True,
    )

    def remove_temp_zip():
        try:
            temp_zip.unlink(missing_ok=True)
        except OSError:
            app.logger.warning("Could not remove temporary archive: %s", temp_zip)

    # send_file sets direct_passthrough=True, which bypasses Response.close() and call_on_close().
    response.direct_passthrough = False
    response.call_on_close(remove_temp_zip)
    return response


@app.get("/api/download")
@login_required
def download():
    """Download a file directly or package a folder and its contents as ZIP."""
    temp_zip: Optional[Path] = None
    handed_off = False
    try:
        virtual, path = resolve_virtual(request.args.get("path", ""), must_exist=True)
        parts = [p for p in virtual.split("/") if p]
        if len(parts) < 2 and path.is_dir():
            abort(400, description="Downloading an entire drive root is not supported.")

        if path.is_file():
            return send_file(path, as_attachment=True, download_name=path.name, conditional=True)

        if not path.is_dir():
            abort(400, description="The selected item is not a downloadable file or folder.")

        drive = parts[0].upper()
        root = get_allowed_drives()[drive]
        folder_name = path.name or "drive"
        temp_zip = _create_temp_zip_path()

        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            _add_folder_to_zip(archive, path, folder_name, root)

        response = _send_temp_zip(temp_zip, f"{folder_name}.zip")
        handed_off = True
        return response

    except FileNotFoundError:
        abort(404)
    except PermissionError:
        abort(403, description="Windows denied access to part of this folder.")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        app.logger.exception("Download failed")
        abort(500, description=f"Could not prepare download: {exc}")
    finally:
        if temp_zip is not None and not handed_off:
            try:
                temp_zip.unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Could not remove failed temporary archive: %s", temp_zip)


@app.post("/api/download_batch")
@login_required
def download_batch():
    """Package multiple selected files/folders into a single ZIP download."""
    verify_csrf()
    payload = request.get_json(silent=True)
    raw_paths = payload.get("paths") if isinstance(payload, dict) else request.form.getlist("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        return jsonify(error="Select at least one file or folder."), 400

    temp_zip: Optional[Path] = None
    handed_off = False
    try:
        allowed_drives = get_allowed_drives()
        resolved_targets: list[tuple[str, Path, Path]] = []
        for raw in raw_paths:
            virtual, path = resolve_virtual(str(raw), must_exist=True)
            parts = [p for p in virtual.split("/") if p]
            if len(parts) < 2:
                return jsonify(error="Downloading an entire drive root is not supported."), 400
            drive = parts[0].upper()
            resolved_targets.append((path.name or "item", path, allowed_drives[drive]))

        temp_zip = _create_temp_zip_path()

        used_names: set[str] = set()
        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            for base_name, target_path, root in resolved_targets:
                arc_name = base_name
                counter = 2
                while arc_name.casefold() in used_names:
                    stem = Path(base_name).stem
                    suffix = Path(base_name).suffix
                    arc_name = f"{stem}_{counter}{suffix}" if target_path.is_file() else f"{base_name}_{counter}"
                    counter += 1
                used_names.add(arc_name.casefold())

                if target_path.is_file():
                    archive.write(target_path, arc_name)
                elif target_path.is_dir():
                    _add_folder_to_zip(archive, target_path, arc_name, root)

        response = _send_temp_zip(temp_zip, "selected_items.zip")
        handed_off = True
        return response
    except FileNotFoundError:
        return jsonify(error="One or more selected items no longer exist."), 404
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return jsonify(error=f"Could not prepare batch download: {exc}"), 400
    finally:
        if temp_zip is not None and not handed_off:
            try:
                temp_zip.unlink(missing_ok=True)
            except OSError:
                pass

def _write_forbidden_response():
    if not is_admin():
        return jsonify(error="Permission denied. Only admin can upload, create folders, rename, or delete."), 403
    if is_read_only():
        return jsonify(error="Server is in Read-Only mode. Uploads, renames, and deletions are disabled."), 403
    return None


def _validate_entry_name(raw_name: str, *, label: str = "name") -> str:
    name = raw_name.strip()
    if not name or name in {".", ".."}:
        raise ValueError(f"Enter a valid {label}.")
    if any(ord(ch) < 32 for ch in name) or any(ch in _WINDOWS_INVALID_CHARS for ch in name):
        raise ValueError(f"{label.capitalize()} contains characters not allowed on Windows.")
    if os.name == "nt":
        if name.endswith(" ") or name.endswith("."):
            raise ValueError(f"{label.capitalize()} cannot end with a space or period on Windows.")
        stem = name.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"'{name}' is a reserved Windows device name.")
    return name


def _unique_upload_name(folder: Path, name: str) -> str:
    candidate = folder / name
    if not candidate.exists():
        return name
    stem = Path(name).stem or "photo"
    suffix = Path(name).suffix
    counter = 1
    while True:
        alt = f"{stem}_{counter}{suffix}"
        if not (folder / alt).exists():
            return alt
        counter += 1


@app.post("/api/upload")
@login_required
def upload():
    verify_csrf()
    denied = _write_forbidden_response()
    if denied is not None:
        return denied
    target_raw = request.form.get("path", "/")
    subfolder = request.form.get("subfolder", "").strip()
    auto_rename = request.form.get("auto_rename", "").strip().lower() in {"1", "true", "yes"}
    try:
        virtual_folder, folder = resolve_virtual(target_raw, must_exist=True)
        if not folder.is_dir():
            return jsonify(error="Upload destination is not a folder."), 400
        if subfolder:
            subfolder = _validate_entry_name(subfolder, label="subfolder name")
            virtual_folder = normalize_virtual(virtual_folder.rstrip("/") + "/" + subfolder)
            _, folder = resolve_virtual(virtual_folder, must_exist=False)
            folder.mkdir(exist_ok=True)
        files = request.files.getlist("files")
        if not files:
            return jsonify(error="Choose at least one file."), 400
        saved = []
        for uploaded in files:
            raw_leaf = Path(uploaded.filename or "").name
            if not raw_leaf:
                continue
            name = _validate_entry_name(raw_leaf, label="filename")
            destination = folder / name
            if destination.exists():
                if auto_rename:
                    name = _unique_upload_name(folder, name)
                else:
                    # Refuse to overwrite existing files to avoid accidental data loss.
                    return jsonify(error=f"'{name}' already exists. Rename it before uploading."), 409
            # Re-check containment after joining user-provided filename.
            virtual_dest = normalize_virtual(virtual_folder.rstrip("/") + "/" + name)
            _, safe_dest = resolve_virtual(virtual_dest, must_exist=False)
            uploaded.save(safe_dest)
            saved.append(name)
        return jsonify(saved=saved, path=virtual_folder)
    except PermissionError:
        return jsonify(error="Windows denied permission to write in this folder."), 403
    except (OSError, ValueError) as exc:
        return jsonify(error=str(exc)), 400

@app.post("/api/mkdir")
@login_required
def mkdir():
    verify_csrf()
    denied = _write_forbidden_response()
    if denied is not None:
        return denied
    try:
        _, folder = resolve_virtual(request.form.get("path", ""), must_exist=True)
        name = _validate_entry_name(request.form.get("name", ""), label="folder name")
        (folder / name).mkdir()
        return jsonify(ok=True)
    except FileExistsError:
        return jsonify(error="That folder already exists."), 409
    except (OSError, ValueError) as exc:
        return jsonify(error=str(exc)), 400

@app.post("/api/rename")
@login_required
def rename():
    verify_csrf()
    denied = _write_forbidden_response()
    if denied is not None:
        return denied
    try:
        virtual = normalize_virtual(request.form.get("path", ""))
        parts = [p for p in virtual.split("/") if p]
        if len(parts) < 2:
            return jsonify(error="Renaming a drive root is not allowed."), 400
        _, source = resolve_virtual(virtual, must_exist=True)
        new_name = _validate_entry_name(request.form.get("name", ""), label="new name")
        if source.name == new_name:
            return jsonify(ok=True)
        destination = source.with_name(new_name)
        if destination.exists():
            # Allow case-only renames on case-insensitive Windows filesystems.
            is_same_target = False
            try:
                is_same_target = os.path.samefile(source, destination)
            except OSError:
                is_same_target = False
            if not (is_same_target and source.name.casefold() == new_name.casefold()):
                return jsonify(error="A file or folder with that name already exists."), 409
        # Validate destination within the same mapped drive.
        drive = parts[0].upper()
        root = get_allowed_drives()[drive]
        dest_resolved_parent = destination.parent.resolve(strict=True)
        if os.path.commonpath([str(root), str(dest_resolved_parent)]).casefold() != str(root).casefold():
            raise ValueError("Access outside the selected drive is blocked.")
        source.rename(destination)
        return jsonify(ok=True)
    except (OSError, ValueError) as exc:
        return jsonify(error=str(exc)), 400

@app.post("/api/delete")
@login_required
def delete():
    verify_csrf()
    denied = _write_forbidden_response()
    if denied is not None:
        return denied
    try:
        virtual = normalize_virtual(request.form.get("path", ""))
        parts = [p for p in virtual.split("/") if p]
        if len(parts) < 2:
            return jsonify(error="Deleting a drive root is not allowed."), 400
        _, target = resolve_virtual(virtual, must_exist=True)
        if target.is_dir():
            # Only remove empty folders; recursive deletion is deliberately disabled.
            target.rmdir()
        else:
            target.unlink()
        return jsonify(ok=True)
    except OSError as exc:
        return jsonify(error=f"Could not delete. Folder may not be empty or Windows may deny access. {exc}"), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.post("/api/delete_batch")
@login_required
def delete_batch():
    verify_csrf()
    denied = _write_forbidden_response()
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    raw_paths = payload.get("paths") if isinstance(payload, dict) else request.form.getlist("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        return jsonify(error="Select at least one item to delete."), 400
    deleted = []
    errors = []
    for raw in raw_paths:
        try:
            virtual = normalize_virtual(str(raw))
            parts = [p for p in virtual.split("/") if p]
            if len(parts) < 2:
                errors.append(f"{virtual}: Deleting a drive root is not allowed.")
                continue
            _, target = resolve_virtual(virtual, must_exist=True)
            if target.is_dir():
                target.rmdir()
            else:
                target.unlink()
            deleted.append(virtual)
        except (OSError, ValueError) as exc:
            errors.append(f"{raw}: {exc}")
    if not deleted and errors:
        return jsonify(error=errors[0], deleted=deleted, errors=errors), 400
    return jsonify(deleted=deleted, errors=errors)


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="Upload exceeds the configured 2 GB request limit."), 413

def create_waitress_server(port: int):
    import waitress

    _cleanup_orphaned_temp_zips()
    return waitress.create_server(
        app,
        host="0.0.0.0",
        port=port,
        threads=8,
        max_request_body_size=MAX_UPLOAD_BYTES,
    )


def run_cli(port: Optional[int] = None) -> None:
    reload_config(required=True)
    detected = discover_drives(force_refresh=True)
    if not detected:
        raise SystemExit("No drives were detected.")
    listen_port = port or get_configured_port()
    permitted = sorted(get_allowed_drives().keys())
    print(f"LAN Drive Explorer: http://{get_client_ip()}:{listen_port}")
    print(f"Permitted drives: {', '.join(permitted) if permitted else 'None'}")
    print(f"Read-only mode: {'ON' if is_read_only() else 'OFF'}")
    print("Use only on a trusted private LAN. Do not expose this server to the internet.")
    server = create_waitress_server(listen_port)
    server.run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="LAN Drive Explorer")
    parser.add_argument("--cli", action="store_true", help="Run headless in console without opening the desktop GUI.")
    parser.add_argument("--port", type=int, default=None, help="TCP port to listen on (default: configured or 5000).")
    args = parser.parse_args()
    if args.cli:
        run_cli(port=args.port)
    else:
        from gui import launch_gui
        launch_gui(initial_port=args.port)
