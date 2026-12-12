#!/usr/bin/env python3
"""Lightweight localhost-only media preview, SQLite3 project manager, and agy session studio."""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

DEFAULT_HOST = "127.0.0.1"
TAILSCALE_V4_NET = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")
CHUNK_SIZE = 64 * 1024
SELF_PATH = Path(__file__).resolve()
APP_DIR = SELF_PATH.parent
INTERNAL_APP_DIR = (APP_DIR / ".app").resolve()
UI_HTML_PATH = INTERNAL_APP_DIR / "ui.html"


def _load_internal_package() -> Any:
    """Load the hidden .app package cleanly regardless of working directory."""
    pkg_name = "_studio_app"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        INTERNAL_APP_DIR / "__init__.py",
        submodule_search_locations=[str(INTERNAL_APP_DIR)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load internal package from {INTERNAL_APP_DIR}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = module
    spec.loader.exec_module(module)
    return module


_load_internal_package()
from _studio_app.agy_runner import (  # noqa: E402
    AgySessionManager,
    delete_project_secret,
    discover_tools,
    list_project_secrets,
    set_project_secret,
)
from _studio_app.db import Database  # noqa: E402

EXTRA_MIME_TYPES = {
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".opus": "audio/opus",
    ".svg": "image/svg+xml",
    ".md": "text/markdown",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".jsx": "text/plain",
}

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".conf", ".csv", ".tsv", ".log", ".xml", ".html", ".htm", ".css", ".js",
    ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".sh", ".bash", ".zsh",
    ".sql", ".env", ".gitignore", ".dockerfile", ".rs", ".go", ".java", ".c",
    ".cpp", ".h", ".hpp", ".rb", ".php",
}

RESTRICTED_INLINE_EXTENSIONS = {".html", ".htm", ".svg"}


def register_mime_types() -> None:
    """Register additional media and text MIME types."""
    for ext, mime in EXTRA_MIME_TYPES.items():
        mimetypes.add_type(mime, ext)


def guess_mime(path: Path) -> str:
    """Guess a MIME type for a file path."""
    mime, _ = mimetypes.guess_type(str(path))
    if mime:
        return mime
    if path.suffix.lower() in TEXT_EXTENSIONS:
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def categorize_path(path: Path, is_dir: bool, mime: str) -> str:
    """Categorize an entry into dir, image, video, audio, pdf, text, or other."""
    if is_dir:
        return "dir"
    ext = path.suffix.lower()
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime == "application/pdf" or ext == ".pdf":
        return "pdf"
    if (
        mime.startswith("text/")
        or mime in {"application/json", "application/xml", "application/yaml", "application/javascript"}
        or ext in TEXT_EXTENSIONS
    ):
        return "text"
    return "other"


def safe_resolve(base_dir: Path, rel_path: str) -> Path:
    """Safely resolve a relative path inside base_dir, blocking traversal and NUL bytes."""
    if "\x00" in rel_path:
        raise PermissionError("Invalid NUL byte in path")
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if normalized:
        segments = [seg for seg in normalized.split("/") if seg != ""]
        if any(seg == ".." for seg in segments):
            raise PermissionError("Path traversal is not allowed")
        candidate = base_dir.joinpath(*segments)
    else:
        candidate = base_dir
    resolved = candidate.resolve()
    if resolved != base_dir and not resolved.is_relative_to(base_dir):
        raise PermissionError("Access outside allowed directory is forbidden")
    return resolved


def sanitize_filename(raw_name: str) -> str:
    """Validate and extract a safe single-component filename."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError("Invalid filename")
    leaf = raw_name.replace("\\", "/").split("/")[-1].strip()
    if not leaf or leaf in {".", ".."}:
        raise ValueError("Invalid filename")
    return leaf


def next_available_path(target_dir: Path, filename: str) -> Path:
    """Return target_dir / filename or stem (N).ext if it already exists."""
    candidate = target_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 1
    while True:
        alt = target_dir / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP Range: bytes=... header against file_size."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match:
        return None
    start_str, end_str = match.groups()
    if not start_str and not end_str:
        return None
    if file_size == 0:
        return None
    if start_str == "":
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return start, end
    start = int(start_str)
    if start >= file_size:
        return None
    end = file_size - 1 if end_str == "" else min(int(end_str), file_size - 1)
    if end < start:
        return None
    return start, end


def format_content_disposition(filename: str) -> str:
    """Build RFC 6266 Content-Disposition header with ASCII fallback and UTF-8 filename*."""
    ascii_safe = filename.encode("ascii", "ignore").decode("ascii")
    ascii_safe = re.sub(r'["\\;\r\n]', "_", ascii_safe).strip() or "download"
    utf8_quoted = quote(filename, safe="")
    return f'attachment; filename="{ascii_safe}"; filename*=UTF-8\'\'{utf8_quoted}'


def build_breadcrumbs(cwd_rel: str) -> list[dict[str, str]]:
    """Build breadcrumb trail for a relative directory path."""
    crumbs = [{"name": "Home", "path": ""}]
    if not cwd_rel:
        return crumbs
    acc: list[str] = []
    for part in cwd_rel.split("/"):
        if part:
            acc.append(part)
            crumbs.append({"name": part, "path": "/".join(acc)})
    return crumbs


def is_protected_path(path: Path, db_path: Path) -> bool:
    """Return True if path resolves to server.py, .app/, or the SQLite DB files."""
    try:
        resolved = path.resolve()
    except OSError:
        return False

    if resolved == SELF_PATH:
        return True
    if resolved == INTERNAL_APP_DIR or resolved.is_relative_to(INTERNAL_APP_DIR):
        return True

    if resolved.name == ".env" or resolved.name.startswith(".env."):
        return True

    db_resolved = db_path.resolve()
    protected_db_files = {
        db_resolved,
        Path(f"{db_resolved}-wal"),
        Path(f"{db_resolved}-shm"),
    }
    return resolved in protected_db_files


_CPU_LOCK = threading.Lock()
_LAST_CPU_SAMPLE: tuple[int, int] | None = None


def _read_proc_stat_totals() -> tuple[int, int] | None:
    """Return (idle_jiffies, total_jiffies) from /proc/stat on Linux."""
    stat_path = Path("/proc/stat")
    if not stat_path.is_file():
        return None
    try:
        first_line = stat_path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return None
    parts = first_line.split()
    if not parts or parts[0] != "cpu" or len(parts) < 5:
        return None
    try:
        vals = [int(x) for x in parts[1:]]
    except ValueError:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return idle, total


def dir_size_bytes(path: Path) -> int:
    """Recursively sum regular file sizes under path without following symlinks."""
    if not path.is_dir():
        return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def get_system_resources(root_dir: Path) -> dict[str, Any]:
    """Collect lightweight server CPU, RAM, and storage metrics using Python stdlib."""
    global _LAST_CPU_SAMPLE
    cpu_pct = 0.0
    sample = _read_proc_stat_totals()
    if sample is not None:
        with _CPU_LOCK:
            prev = _LAST_CPU_SAMPLE
            if prev is None:
                time.sleep(0.08)
                sample2 = _read_proc_stat_totals()
                if sample2 is not None:
                    prev = sample
                    sample = sample2
            _LAST_CPU_SAMPLE = sample
        if prev is not None:
            d_total = max(0, sample[1] - prev[1])
            d_idle = max(0, sample[0] - prev[0])
            if d_total > 0:
                cpu_pct = round(max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0)), 1)
    else:
        try:
            load1 = os.getloadavg()[0]
            cores = os.cpu_count() or 1
            cpu_pct = round(max(0.0, min(100.0, (load1 / cores) * 100.0)), 1)
        except OSError:
            cpu_pct = 0.0

    ram_total = 0
    ram_avail = 0
    meminfo_path = Path("/proc/meminfo")
    if meminfo_path.is_file():
        try:
            for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    ram_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    ram_avail = int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            pass
    ram_used = max(0, ram_total - ram_avail) if ram_total > 0 else 0
    ram_pct = round((ram_used / ram_total) * 100.0, 1) if ram_total > 0 else 0.0

    du = shutil.disk_usage(root_dir)
    disk_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0

    projects_storage = dir_size_bytes(root_dir / "projects")
    db_storage = 0
    for suffix in ("", "-wal", "-shm"):
        cand = root_dir / f".editor.db{suffix}"
        try:
            if cand.is_file():
                db_storage += cand.stat().st_size
        except OSError:
            pass
    studio_storage = projects_storage + db_storage

    return {
        "cpu_percent": cpu_pct,
        "ram_used_bytes": ram_used,
        "ram_total_bytes": ram_total,
        "ram_percent": ram_pct,
        "disk_used_bytes": du.used,
        "disk_free_bytes": du.free,
        "disk_total_bytes": du.total,
        "disk_percent": disk_pct,
        "projects_storage_bytes": projects_storage,
        "db_storage_bytes": db_storage,
        "studio_storage_bytes": studio_storage,
    }


def is_allowed_private_ip(ip_str: str) -> tuple[bool, str]:
    """Allow only loopback or Tailscale CGNAT/ULA private IP addresses."""
    try:
        ip = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False, "invalid"
    if ip.is_loopback:
        return True, "loopback"
    if (ip.version == 4 and ip in TAILSCALE_V4_NET) or (
        ip.version == 6 and ip in TAILSCALE_V6_NET
    ):
        return True, "tailscale"
    return False, "forbidden"


def detect_tailscale_ip() -> str | None:
    """Detect local Tailscale IPv4 address without contacting external hosts."""
    try:
        res = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                candidate = line.strip()
                ok, kind = is_allowed_private_ip(candidate)
                if ok and kind == "tailscale":
                    return candidate
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        res = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0:
            fallback: str | None = None
            for line in res.stdout.splitlines():
                parts = line.split()
                if "inet" not in parts:
                    continue
                iface = parts[1] if len(parts) > 1 else ""
                inet_idx = parts.index("inet")
                if inet_idx + 1 >= len(parts):
                    continue
                ip_part = parts[inet_idx + 1].split("/")[0].strip()
                ok, kind = is_allowed_private_ip(ip_part)
                if ok and kind == "tailscale":
                    if iface.startswith("tailscale"):
                        return ip_part
                    if fallback is None:
                        fallback = ip_part
            if fallback:
                return fallback
    except (OSError, subprocess.SubprocessError):
        pass

    return None


def resolve_bind_hosts(
    host_arg: str | None, enable_tailscale: bool
) -> list[tuple[str, str]]:
    """Resolve and validate bind host(s), rejecting public, LAN, and wildcard IPs."""
    targets: list[tuple[str, str]] = []

    def _append_unique(ip_str: str, kind: str) -> None:
        if not any(existing_ip == ip_str for existing_ip, _ in targets):
            targets.append((ip_str, kind))

    if host_arg is not None:
        raw = host_arg.strip()
        lower = raw.lower()
        if lower == "localhost":
            _append_unique("127.0.0.1", "loopback")
        elif lower == "tailscale":
            ts_ip = detect_tailscale_ip()
            if not ts_ip:
                raise ValueError(
                    "Tailscale IPv4 not detected. Make sure Tailscale is connected or pass --host <100.x.y.z>."
                )
            _append_unique(ts_ip, "tailscale")
        else:
            ok, kind = is_allowed_private_ip(raw)
            if not ok:
                raise ValueError(
                    f"Refusing to bind to '{host_arg}'. Only loopback (127.0.0.1 / ::1) "
                    "and Tailscale private IPs (100.64.0.0/10, fd7a:115c:a1e0::/48) are allowed."
                )
            normalized = str(ipaddress.ip_address(raw))
            _append_unique(normalized, kind)
    else:
        _append_unique(DEFAULT_HOST, "loopback")

    if enable_tailscale and not any(kind == "tailscale" for _, kind in targets):
        ts_ip = detect_tailscale_ip()
        if not ts_ip:
            raise ValueError(
                "Tailscale IPv4 not detected. Make sure Tailscale is connected or pass --host <100.x.y.z>."
            )
        _append_unique(ts_ip, "tailscale")

    return targets


def format_url(host: str, port: int) -> str:
    """Format an HTTP URL for IPv4 or IPv6 host."""
    ip = ipaddress.ip_address(host)
    if ip.version == 6:
        return f"http://[{ip.compressed}]:{port}"
    return f"http://{ip.compressed}:{port}"


class StudioHTTPServer(ThreadingHTTPServer):
    """Multi-threaded private HTTP server with SQLite3 and agy manager state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        root_dir: Path,
        db: Database,
        agy_manager: AgySessionManager,
        ui_html: str,
    ) -> None:
        self.address_family = (
            socket.AF_INET6
            if ipaddress.ip_address(server_address[0]).version == 6
            else socket.AF_INET
        )
        self.root_dir = root_dir
        self.db = db
        self.agy_manager = agy_manager
        self.ui_html = ui_html
        self._ui_lock = threading.Lock()
        self._ui_mtime: float = 0.0
        self._ui_bytes: bytes = ui_html.encode("utf-8")
        try:
            self._ui_mtime = UI_HTML_PATH.stat().st_mtime
        except OSError:
            pass
        super().__init__(server_address, StudioHandler)

    def get_ui_html_bytes(self) -> bytes:
        """Return ui.html bytes, reloading automatically when the file mtime changes."""
        try:
            mtime = UI_HTML_PATH.stat().st_mtime
        except OSError:
            return self._ui_bytes
        if mtime != self._ui_mtime:
            with self._ui_lock:
                if mtime != self._ui_mtime:
                    self.ui_html = UI_HTML_PATH.read_text(encoding="utf-8")
                    self._ui_bytes = self.ui_html.encode("utf-8")
                    self._ui_mtime = mtime
        return self._ui_bytes

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Suppress noisy tracebacks for normal client socket disconnects/resets."""
        exc = sys.exc_info()[1]
        if isinstance(
            exc,
            (
                ConnectionResetError,
                BrokenPipeError,
                ConnectionAbortedError,
                TimeoutError,
                socket.timeout,
            ),
        ):
            return
        super().handle_error(request, client_address)


class StudioHandler(BaseHTTPRequestHandler):
    """HTTP handler for projects, agy chat/SSE, and project-scoped media."""

    protocol_version = "HTTP/1.1"
    server: StudioHTTPServer

    def setup(self) -> None:
        """Configure a keep-alive socket timeout so idle sockets close cleanly."""
        super().setup()
        try:
            self.request.settimeout(30.0)
        except OSError:
            pass

    def handle_one_request(self) -> None:
        """Handle a single HTTP request while ignoring abrupt client resets."""
        try:
            super().handle_one_request()
        except (
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
            TimeoutError,
            socket.timeout,
            OSError,
        ):
            self.close_connection = True

    def log_error(self, format: str, *args: Any) -> None:
        """Suppress noisy idle keep-alive socket timeout messages."""
        if isinstance(format, str) and format.startswith("Request timed out:"):
            return
        super().log_error(format, *args)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep console output concise."""
        sys.stderr.write(f"[{self.log_date_time_string()}] {self.address_string()} {format % args}\n")

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        """Send a JSON response with Content-Length."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: int, message: str) -> None:
        """Send a structured JSON error response."""
        self.send_json(status, {"error": message})

    def read_json_body(self, allow_empty: bool = False) -> dict[str, Any]:
        """Read and parse a JSON request body."""
        length_str = self.headers.get("Content-Length")
        if length_str is None:
            if allow_empty:
                return {}
            raise ValueError("Missing Content-Length header")
        length = int(length_str)
        if length == 0 and allow_empty:
            return {}
        if length <= 0 or length > 1024 * 1024:
            raise ValueError("Invalid JSON body size")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def is_protected(self, path: Path) -> bool:
        """Check whether path is an internal server/database file."""
        return is_protected_path(path, self.server.db.db_path)

    def resolve_project_dir(self, project_id: int) -> tuple[dict[str, Any], Path]:
        """Load project from SQLite3 and safely resolve its directory."""
        project = self.server.db.get_project(project_id)
        if not project:
            raise FileNotFoundError("Project not found")
        proj_dir = safe_resolve(self.server.root_dir, project["dir_path"])
        proj_dir.mkdir(parents=True, exist_ok=True)
        return project, proj_dir

    def resolve_base_dir(self, project_id_raw: Any) -> Path:
        """Resolve either a project directory or fallback root_dir when omitted."""
        if project_id_raw in (None, ""):
            return self.server.root_dir
        _, proj_dir = self.resolve_project_dir(int(project_id_raw))
        return proj_dir

    def stream_file(self, path: Path, as_download: bool, head_only: bool = False) -> None:
        """Stream a file inline (with Range support) or as an attachment."""
        if not path.exists() or not path.is_file():
            self.send_error_json(HTTPStatus.NOT_FOUND, "File not found")
            return

        file_size = path.stat().st_size
        mime = guess_mime(path)
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if not as_download and range_header:
            parsed = parse_byte_range(range_header, file_size)
            if parsed is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            status = HTTPStatus.PARTIAL_CONTENT

        content_length = 0 if file_size == 0 else (end - start + 1)

        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if as_download else mime)
        self.send_header("Content-Length", str(content_length))
        self.send_header("X-Content-Type-Options", "nosniff")

        if as_download:
            self.send_header("Content-Disposition", format_content_disposition(path.name))
        else:
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            if path.suffix.lower() in RESTRICTED_INLINE_EXTENSIONS:
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")

        self.end_headers()
        if head_only or content_length == 0:
            return

        try:
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (
            BrokenPipeError,
            ConnectionResetError,
            ConnectionAbortedError,
            TimeoutError,
            socket.timeout,
        ):
            pass

    def handle_list(self, query: dict[str, list[str]]) -> None:
        """Handle GET /api/list."""
        base_dir = self.resolve_base_dir(query.get("project_id", [""])[0])
        rel_dir = query.get("path", [""])[0]
        show_hidden = query.get("show_hidden", ["0"])[0] == "1"
        target_dir = safe_resolve(base_dir, rel_dir)
        if not target_dir.exists() or not target_dir.is_dir():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Directory not found")
            return

        cwd_rel = "" if target_dir == base_dir else target_dir.relative_to(base_dir).as_posix()
        items: list[dict[str, Any]] = []

        for entry in sorted(target_dir.iterdir(), key=lambda p: p.name.lower()):
            name = entry.name
            if not show_hidden:
                if name.startswith(".") or name == "__pycache__" or self.is_protected(entry):
                    continue
            try:
                stat = entry.stat()
                is_dir = entry.is_dir()
            except OSError:
                continue
            mime = "inode/directory" if is_dir else guess_mime(entry)
            rel_item = entry.relative_to(base_dir).as_posix()
            items.append({
                "name": name,
                "path": rel_item,
                "abs_path": str(entry.resolve()),
                "is_dir": is_dir,
                "size": 0 if is_dir else stat.st_size,
                "mtime": stat.st_mtime,
                "mime": mime,
                "category": categorize_path(entry, is_dir, mime),
            })

        self.send_json(HTTPStatus.OK, {
            "root": str(base_dir),
            "cwd": cwd_rel,
            "breadcrumbs": build_breadcrumbs(cwd_rel),
            "items": items,
        })

    def handle_upload(self, query: dict[str, list[str]]) -> None:
        """Handle raw streaming POST /api/upload."""
        base_dir = self.resolve_base_dir(query.get("project_id", [""])[0])
        rel_dir = query.get("dir", [""])[0]
        raw_name = query.get("name", [""])[0]
        overwrite = query.get("overwrite", ["0"])[0] == "1"

        target_dir = safe_resolve(base_dir, rel_dir)
        if not target_dir.exists() or not target_dir.is_dir():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Target directory not found")
            return

        filename = sanitize_filename(raw_name)
        candidate = target_dir / filename
        if self.is_protected(candidate):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Cannot overwrite protected file")
            return

        dest = candidate if overwrite else next_available_path(target_dir, filename)
        if self.is_protected(dest):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Cannot overwrite protected file")
            return

        length_str = self.headers.get("Content-Length")
        if length_str is None:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "Missing Content-Length header")
            return
        total_bytes = int(length_str)
        if total_bytes < 0:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
            return

        tmp_path = target_dir / f".upload.{secrets.token_hex(8)}.tmp"
        written = 0
        try:
            with tmp_path.open("wb") as fh:
                remaining = total_bytes
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise IOError("Unexpected EOF while reading upload body")
                    fh.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        rel_saved = dest.relative_to(base_dir).as_posix()
        self.send_json(HTTPStatus.CREATED, {
            "ok": True,
            "name": dest.name,
            "path": rel_saved,
            "size": written,
        })

    def handle_mkdir(self) -> None:
        """Handle POST /api/mkdir."""
        data = self.read_json_body()
        base_dir = self.resolve_base_dir(data.get("project_id"))
        rel_dir = str(data.get("dir", ""))
        name = sanitize_filename(str(data.get("name", "")))
        parent = safe_resolve(base_dir, rel_dir)
        if not parent.exists() or not parent.is_dir():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Parent directory not found")
            return
        new_dir = parent / name
        if self.is_protected(new_dir):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Protected path")
            return
        if new_dir.exists():
            self.send_error_json(HTTPStatus.CONFLICT, "Target already exists")
            return
        new_dir.mkdir(parents=False, exist_ok=False)
        self.send_json(HTTPStatus.CREATED, {
            "ok": True,
            "path": new_dir.relative_to(base_dir).as_posix(),
        })

    def handle_rename(self) -> None:
        """Handle POST /api/rename."""
        data = self.read_json_body()
        base_dir = self.resolve_base_dir(data.get("project_id"))
        rel_path = str(data.get("path", ""))
        new_name = sanitize_filename(str(data.get("new_name", "")))
        src = safe_resolve(base_dir, rel_path)
        if src == base_dir or self.is_protected(src):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Cannot rename protected path")
            return
        if not src.exists():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Source path not found")
            return
        dest = src.parent / new_name
        if self.is_protected(dest):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Cannot overwrite protected file")
            return
        if dest.exists():
            self.send_error_json(HTTPStatus.CONFLICT, "Destination already exists")
            return
        src.rename(dest)
        self.send_json(HTTPStatus.OK, {
            "ok": True,
            "path": dest.relative_to(base_dir).as_posix(),
        })

    def handle_delete(self) -> None:
        """Handle POST /api/delete."""
        data = self.read_json_body()
        base_dir = self.resolve_base_dir(data.get("project_id"))
        rel_path = str(data.get("path", ""))
        target = safe_resolve(base_dir, rel_path)
        if target == base_dir or self.is_protected(target):
            self.send_error_json(HTTPStatus.FORBIDDEN, "Cannot delete protected path")
            return
        if not target.exists():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Path not found")
            return
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        self.send_json(HTTPStatus.OK, {"ok": True})

    def handle_sse_events(self, project_id: int) -> None:
        """Stream Server-Sent Events for a project's agy session."""
        project = self.server.db.get_project(project_id)
        if not project:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
            return

        self.close_connection = True
        try:
            self.request.settimeout(None)
        except OSError:
            pass
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub_q = self.server.agy_manager.subscribe(project_id)
        try:
            init_payload = json.dumps({
                "project_id": project_id,
                "session_status": project["session_status"],
                "conversation_id": project["conversation_id"],
            })
            self.wfile.write(f"event: connected\ndata: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    ev_type, ev_data = sub_q.get(timeout=15.0)
                    encoded = json.dumps(ev_data, ensure_ascii=False)
                    msg = f"event: {ev_type}\ndata: {encoded}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.agy_manager.unsubscribe(project_id, sub_q)

    def _serve_get_or_head(self, head_only: bool) -> None:
        """Shared dispatcher for GET and HEAD requests."""
        parsed = urlsplit(self.path)
        route = parsed.path

        if route == "/":
            body = self.server.get_ui_html_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return

        if not head_only and route == "/api/projects":
            projects = self.server.db.list_projects()
            for proj in projects:
                proj_dir = (self.server.root_dir / proj["dir_path"]).resolve()
                proj["storage_bytes"] = dir_size_bytes(proj_dir)
            self.send_json(HTTPStatus.OK, {"projects": projects})
            return

        if not head_only and route == "/api/models":
            qs = parse_qs(parsed.query, keep_blank_values=True)
            force_refresh = qs.get("refresh", ["0"])[0] == "1"
            self.send_json(
                HTTPStatus.OK,
                self.server.agy_manager.list_models(force_refresh=force_refresh),
            )
            return

        if not head_only and route == "/api/usage":
            qs = parse_qs(parsed.query, keep_blank_values=True)
            force_refresh = qs.get("refresh", ["0"])[0] == "1"
            self.send_json(
                HTTPStatus.OK,
                self.server.agy_manager.get_account_usage(refresh=force_refresh),
            )
            return

        if not head_only and route == "/api/system":
            self.send_json(HTTPStatus.OK, get_system_resources(self.server.root_dir))
            return

        if not head_only:
            m_msgs = re.fullmatch(r"/api/projects/(\d+)/messages", route)
            if m_msgs:
                proj_id = int(m_msgs.group(1))
                project = self.server.db.get_project(proj_id)
                if not project:
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                    return
                msgs = self.server.db.list_messages(proj_id)
                self.send_json(HTTPStatus.OK, {"project": project, "messages": msgs})
                return

            m_events = re.fullmatch(r"/api/projects/(\d+)/events", route)
            if m_events:
                self.handle_sse_events(int(m_events.group(1)))
                return

            m_tools = re.fullmatch(r"/api/projects/(\d+)/tools", route)
            if m_tools:
                proj_id = int(m_tools.group(1))
                project = self.server.db.get_project(proj_id)
                if not project:
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                    return
                proj_dir = (self.server.root_dir / project["dir_path"]).resolve()
                self.send_json(HTTPStatus.OK, {"tools": discover_tools(proj_dir, self.server.root_dir)})
                return

            m_secrets = re.fullmatch(r"/api/projects/(\d+)/secrets", route)
            if m_secrets:
                proj_id = int(m_secrets.group(1))
                project = self.server.db.get_project(proj_id)
                if not project:
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                    return
                proj_dir = (self.server.root_dir / project["dir_path"]).resolve()
                self.send_json(HTTPStatus.OK, {"secrets": list_project_secrets(proj_dir)})
                return

            if route == "/api/list":
                self.handle_list(parse_qs(parsed.query, keep_blank_values=True))
                return

        m_proj_media = re.fullmatch(r"/p/(\d+)/(media|download)/(.*)", route)
        if m_proj_media:
            proj_id = int(m_proj_media.group(1))
            action = m_proj_media.group(2)
            rel = unquote(m_proj_media.group(3))
            _, proj_dir = self.resolve_project_dir(proj_id)
            target = safe_resolve(proj_dir, rel)
            if self.is_protected(target):
                self.send_error_json(HTTPStatus.FORBIDDEN, "Protected file")
                return
            self.stream_file(target, as_download=(action == "download"), head_only=head_only)
            return

        if route.startswith("/media/"):
            rel = unquote(route[len("/media/"):])
            target = safe_resolve(self.server.root_dir, rel)
            if self.is_protected(target):
                self.send_error_json(HTTPStatus.FORBIDDEN, "Protected file")
                return
            self.stream_file(target, as_download=False, head_only=head_only)
            return

        if route.startswith("/download/"):
            rel = unquote(route[len("/download/"):])
            target = safe_resolve(self.server.root_dir, rel)
            if self.is_protected(target):
                self.send_error_json(HTTPStatus.FORBIDDEN, "Protected file")
                return
            self.stream_file(target, as_download=True, head_only=head_only)
            return

        self.send_error_json(HTTPStatus.NOT_FOUND, "Endpoint not found")

    def _handle_post_routes(self) -> None:
        """Dispatch POST requests."""
        parsed = urlsplit(self.path)
        route = parsed.path

        if route == "/api/projects":
            data = self.read_json_body()
            project = self.server.db.create_project(
                root_dir=self.server.root_dir,
                name=str(data.get("name", "")),
                description=str(data.get("description", "")),
                instructions=str(data.get("instructions", "")),
                default_mode=str(data.get("default_mode", "accept-edits")),
                default_model=str(data.get("default_model", "")),
                default_effort=str(data.get("default_effort", "")),
                skip_permissions=bool(data.get("skip_permissions", False)),
            )
            self.send_json(HTTPStatus.CREATED, {"project": project})
            return

        m_update = re.fullmatch(r"/api/projects/(\d+)/update", route)
        if m_update:
            proj_id = int(m_update.group(1))
            data = self.read_json_body()
            allowed = {
                k: data[k]
                for k in (
                    "name",
                    "description",
                    "instructions",
                    "default_mode",
                    "default_model",
                    "default_effort",
                    "skip_permissions",
                )
                if k in data
            }
            updated = self.server.db.update_project(proj_id, **allowed)
            if not updated:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            self.send_json(HTTPStatus.OK, {"project": updated})
            return

        m_del = re.fullmatch(r"/api/projects/(\d+)/delete", route)
        if m_del:
            proj_id = int(m_del.group(1))
            data = self.read_json_body(allow_empty=True)
            delete_files = bool(data.get("delete_files", False))
            if self.server.agy_manager.is_running(proj_id):
                self.server.agy_manager.stop(proj_id)
            deleted = self.server.db.delete_project(proj_id)
            if not deleted:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            if delete_files:
                projects_root = (self.server.root_dir / "projects").resolve()
                target = (self.server.root_dir / deleted["dir_path"]).resolve()
                if (
                    target != projects_root
                    and target != self.server.root_dir
                    and target.is_relative_to(projects_root)
                    and target.exists()
                    and not self.is_protected(target)
                ):
                    shutil.rmtree(target)
            self.send_json(HTTPStatus.OK, {"ok": True, "deleted": deleted})
            return

        m_chat = re.fullmatch(r"/api/projects/(\d+)/chat", route)
        if m_chat:
            proj_id = int(m_chat.group(1))
            data = self.read_json_body()
            try:
                res = self.server.agy_manager.send_prompt(
                    project_id=proj_id,
                    prompt=str(data.get("prompt", "")),
                    mode=data.get("mode"),
                    model=data.get("model"),
                    effort=data.get("effort"),
                    skip_permissions=data.get("skip_permissions"),
                    cwd=data.get("cwd"),
                )
            except RuntimeError as exc:
                self.send_error_json(HTTPStatus.CONFLICT, str(exc))
                return
            self.send_json(HTTPStatus.ACCEPTED, res)
            return

        m_stop = re.fullmatch(r"/api/projects/(\d+)/stop", route)
        if m_stop:
            proj_id = int(m_stop.group(1))
            project = self.server.db.get_project(proj_id)
            if not project:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            stopped = self.server.agy_manager.stop(proj_id)
            self.send_json(HTTPStatus.OK, {"ok": True, "stopped": stopped})
            return

        m_reset = re.fullmatch(r"/api/projects/(\d+)/reset-session", route)
        if m_reset:
            proj_id = int(m_reset.group(1))
            if self.server.agy_manager.is_running(proj_id):
                self.send_error_json(HTTPStatus.CONFLICT, "Stop the running session before resetting")
                return
            data = self.read_json_body(allow_empty=True)
            clear_history = bool(data.get("clear_history", False))
            project = self.server.db.reset_session(proj_id, clear_history=clear_history)
            if not project:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            self.send_json(HTTPStatus.OK, {"project": project})
            return

        m_tools_del = re.fullmatch(r"/api/projects/(\d+)/tools/delete", route)
        if m_tools_del:
            proj_id = int(m_tools_del.group(1))
            project = self.server.db.get_project(proj_id)
            if not project:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            data = self.read_json_body()
            rel_path = str(data.get("rel_path", "")).strip()
            if not (rel_path.startswith(".tools/") or rel_path.startswith(".agy/skills/")):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "Invalid tool path")
                return
            proj_dir = (self.server.root_dir / project["dir_path"]).resolve()
            target = safe_resolve(proj_dir, rel_path)
            if target.is_file():
                target.unlink()
            elif target.is_dir() and rel_path.startswith(".agy/skills/"):
                shutil.rmtree(target)
            else:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Tool not found")
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "tools": discover_tools(proj_dir, self.server.root_dir)})
            return

        m_sec_set = re.fullmatch(r"/api/projects/(\d+)/secrets/set", route)
        if m_sec_set:
            proj_id = int(m_sec_set.group(1))
            project = self.server.db.get_project(proj_id)
            if not project:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            data = self.read_json_body()
            proj_dir = (self.server.root_dir / project["dir_path"]).resolve()
            try:
                secrets = set_project_secret(proj_dir, str(data.get("key", "")), str(data.get("value", "")))
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "secrets": secrets})
            return

        m_sec_del = re.fullmatch(r"/api/projects/(\d+)/secrets/delete", route)
        if m_sec_del:
            proj_id = int(m_sec_del.group(1))
            project = self.server.db.get_project(proj_id)
            if not project:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Project not found")
                return
            data = self.read_json_body()
            proj_dir = (self.server.root_dir / project["dir_path"]).resolve()
            secrets = delete_project_secret(proj_dir, str(data.get("key", "")))
            self.send_json(HTTPStatus.OK, {"ok": True, "secrets": secrets})
            return

        if route == "/api/accounts/switch":
            data = self.read_json_body()
            account = str(data.get("account", "")).strip()
            target = str(data.get("target", "agy")).strip() or "agy"
            try:
                res = self.server.agy_manager.switch_account(account, target=target)
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            except RuntimeError as exc:
                self.send_error_json(HTTPStatus.CONFLICT, str(exc))
                return
            self.send_json(HTTPStatus.OK, res)
            return

        if route == "/api/upload":
            self.handle_upload(parse_qs(parsed.query, keep_blank_values=True))
        elif route == "/api/mkdir":
            self.handle_mkdir()
        elif route == "/api/rename":
            self.handle_rename()
        elif route == "/api/delete":
            self.handle_delete()
        else:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Endpoint not found")

    def _dispatch(self, fn: Any) -> None:
        """Execute a handler function with consistent JSON error mapping."""
        try:
            fn()
        except PermissionError as exc:
            self.send_error_json(HTTPStatus.FORBIDDEN, str(exc))
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except FileNotFoundError as exc:
            self.send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except Exception as exc:
            self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_GET(self) -> None:
        """Handle HTTP GET."""
        self._dispatch(lambda: self._serve_get_or_head(head_only=False))

    def do_HEAD(self) -> None:
        """Handle HTTP HEAD."""
        self._dispatch(lambda: self._serve_get_or_head(head_only=True))

    def do_POST(self) -> None:
        """Handle HTTP POST."""
        self._dispatch(self._handle_post_routes)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Lightweight private (localhost / Tailscale) media preview, SQLite3 project manager, and agy studio."
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind IP: 127.0.0.1, ::1, 'tailscale', or a Tailscale IP (100.64.0.0/10, fd7a:115c:a1e0::/48). Public IPs and 0.0.0.0 are blocked.",
    )
    parser.add_argument(
        "--tailscale",
        action="store_true",
        help="Bind to both 127.0.0.1 and the local Tailscale private IP simultaneously.",
    )
    parser.add_argument("--port", type=int, default=8080, help="Port to listen on (default: 8080)")
    parser.add_argument("--dir", default=".", help="Workspace root directory (default: current directory)")
    parser.add_argument("--db", default=None, help="Path to SQLite3 database (default: <dir>/.editor.db)")
    parser.add_argument("--agy-bin", default=None, help="Path to agy CLI executable (default: auto-detect)")
    return parser.parse_args(argv)


def main() -> int:
    """Entry point."""
    register_mime_types()
    args = parse_args()
    try:
        bind_targets = resolve_bind_hosts(args.host, args.tailscale)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    root_dir = Path(args.dir).resolve()
    if not root_dir.exists() or not root_dir.is_dir():
        print(f"Error: directory does not exist: {root_dir}", file=sys.stderr)
        return 1

    if not UI_HTML_PATH.is_file():
        print(f"Error: UI file missing: {UI_HTML_PATH}", file=sys.stderr)
        return 1

    db_path = Path(args.db).resolve() if args.db else (root_dir / ".editor.db").resolve()
    db = Database(db_path)
    db.reset_stale_running_states()
    db.ensure_default_project(root_dir)

    agy_manager = AgySessionManager(db=db, root_dir=root_dir, agy_bin=args.agy_bin)
    ui_html = UI_HTML_PATH.read_text(encoding="utf-8")

    servers: list[tuple[StudioHTTPServer, str]] = []
    bind_port = args.port
    try:
        for idx, (bind_host, kind) in enumerate(bind_targets):
            srv = StudioHTTPServer((bind_host, bind_port), root_dir, db, agy_manager, ui_html)
            if idx == 0 and bind_port == 0:
                bind_port = srv.server_address[1]
            servers.append((srv, kind))
    except OSError as exc:
        print(f"Error: failed to bind {bind_host}:{bind_port}: {exc}", file=sys.stderr)
        for srv, _ in servers:
            srv.server_close()
        return 1

    if servers:
        agy_manager.studio_port = servers[0][0].server_address[1]

    print(f"Workspace root    : {root_dir}")
    print(f"SQLite3 database  : {db_path}")
    print(f"AGY executable    : {agy_manager.agy_bin}")
    for srv, kind in servers:
        label = "Localhost URL     " if kind == "loopback" else "Tailscale URL     "
        host_bound, port_bound = srv.server_address[0], srv.server_address[1]
        print(f"{label}: {format_url(host_bound, port_bound)}")
    print("Press Ctrl+C to stop.")

    bg_threads: list[threading.Thread] = []
    primary_server = servers[0][0]
    for srv, _ in servers[1:]:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        bg_threads.append(t)

    try:
        primary_server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        agy_manager.stop_all()
        for srv, _ in servers[1:]:
            srv.shutdown()
        for srv, _ in servers:
            srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
