"""Virtual drive mount bridges (`efm mount`): WebDAV (default) & optional FUSE/WinFsp."""

from __future__ import annotations

import collections
import email.utils
import html
import http.server
import mimetypes
import os
import posixpath
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Dict, List, Optional, Tuple

from .client import EfmClient, FileEntry
from .protocol import EfmCommandError, ErrCode


def normalize_drive(drive: str) -> str:
    d = (drive or "sd0:").strip()
    if not d.endswith(":"):
        d += ":"
    return d


def normalize_rel_path(path: str) -> str:
    s = (path or "/").replace("\\", "/").strip()
    if not s.startswith("/"):
        s = "/" + s
    parts: List[str] = []
    for seg in s.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise PermissionError("Path traversal outside mounted drive is not allowed")
        parts.append(seg)
    return "/" + "/".join(parts)


def join_remote(drive: str, rel: str) -> str:
    drv = normalize_drive(drive)
    r = normalize_rel_path(rel)
    return f"{drv}{r}"


def _format_http_date(ts: int) -> str:
    if ts <= 0:
        ts = int(time.time())
    return email.utils.formatdate(float(ts), usegmt=True)


class VirtualDriveCache:
    """Thread-safe TTL directory/metadata cache and small-file LRU cache."""

    def __init__(
        self,
        ttl_seconds: float = 5.0,
        max_file_bytes: int = 256 * 1024,
        max_file_entries: int = 64,
    ):
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_file_bytes = max(0, int(max_file_bytes))
        self.max_file_entries = max(1, int(max_file_entries))
        self._lock = threading.RLock()
        self._dirs: Dict[str, Tuple[float, List[FileEntry]]] = {}
        self._files: "collections.OrderedDict[str, Tuple[int, int, bytes]]" = collections.OrderedDict()
        self.dir_hits = 0
        self.dir_misses = 0
        self.file_hits = 0
        self.file_misses = 0

    def get_dir(self, rel_dir: str) -> Optional[List[FileEntry]]:
        key = normalize_rel_path(rel_dir)
        with self._lock:
            item = self._dirs.get(key)
            if item is None:
                self.dir_misses += 1
                return None
            ts, entries = item
            if self.ttl_seconds <= 0.0 or (time.monotonic() - ts) > self.ttl_seconds:
                self._dirs.pop(key, None)
                self.dir_misses += 1
                return None
            self.dir_hits += 1
            return list(entries)

    def put_dir(self, rel_dir: str, entries: List[FileEntry]) -> None:
        key = normalize_rel_path(rel_dir)
        with self._lock:
            self._dirs[key] = (time.monotonic(), list(entries))

    def get_cached_entry(self, rel_path: str) -> Optional[FileEntry]:
        key = normalize_rel_path(rel_path)
        if key == "/":
            return FileEntry(name="", is_dir=True, size=0, mtime=int(time.time()))
        parent = posixpath.dirname(key) or "/"
        name = posixpath.basename(key)
        entries = self.get_dir(parent)
        if entries is None:
            return None
        for e in entries:
            if e.name == name:
                return e
        return None

    def get_file_bytes(
        self,
        rel_path: str,
        expected_size: Optional[int] = None,
        expected_mtime: Optional[int] = None,
    ) -> Optional[bytes]:
        key = normalize_rel_path(rel_path)
        with self._lock:
            item = self._files.get(key)
            if item is None:
                self.file_misses += 1
                return None
            mtime, size, data = item
            if expected_size is not None and size != expected_size:
                self._files.pop(key, None)
                self.file_misses += 1
                return None
            if expected_mtime is not None and expected_mtime > 0 and mtime != expected_mtime:
                self._files.pop(key, None)
                self.file_misses += 1
                return None
            self._files.move_to_end(key)
            self.file_hits += 1
            return data

    def put_file_bytes(self, rel_path: str, data: bytes, mtime: int = 0) -> None:
        if len(data) > self.max_file_bytes:
            return
        key = normalize_rel_path(rel_path)
        with self._lock:
            self._files[key] = (mtime, len(data), data)
            self._files.move_to_end(key)
            while len(self._files) > self.max_file_entries:
                self._files.popitem(last=False)

    def invalidate(self, rel_path: str) -> None:
        key = normalize_rel_path(rel_path)
        parent = posixpath.dirname(key) or "/"
        with self._lock:
            self._dirs.pop(key, None)
            self._dirs.pop(parent, None)
            prefix = "/" if key == "/" else key + "/"
            for k in [d for d in self._dirs if d.startswith(prefix)]:
                self._dirs.pop(k, None)
            self._files.pop(key, None)
            for k in [f for f in self._files if f.startswith(prefix)]:
                self._files.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._dirs.clear()
            self._files.clear()


class _BridgeBackend:
    """Shared EfmClient operations with VirtualDriveCache for WebDAV & FUSE."""

    def __init__(self, client: EfmClient, drive: str, cache: VirtualDriveCache):
        self.client = client
        self.drive = normalize_drive(drive)
        self.cache = cache

    def list_dir(self, rel_dir: str) -> List[FileEntry]:
        key = normalize_rel_path(rel_dir)
        cached = self.cache.get_dir(key)
        if cached is not None:
            return cached
        entries = self.client.list_dir(join_remote(self.drive, key))
        visible = [e for e in entries if not e.name.endswith(".efm.tmp")]
        self.cache.put_dir(key, visible)
        return visible

    def stat(self, rel_path: str) -> Optional[FileEntry]:
        key = normalize_rel_path(rel_path)
        if key == "/":
            return FileEntry(name="", is_dir=True, size=0, mtime=int(time.time()))
        parent = posixpath.dirname(key) or "/"
        name = posixpath.basename(key)
        try:
            entries = self.list_dir(parent)
        except EfmCommandError as exc:
            if exc.code == ErrCode.NOT_FOUND:
                return None
            raise
        for e in entries:
            if e.name == name:
                return e
        return None

    def read_bytes(self, rel_path: str, st: Optional[FileEntry] = None) -> bytes:
        key = normalize_rel_path(rel_path)
        cached = self.cache.get_file_bytes(
            key,
            expected_size=st.size if st else None,
            expected_mtime=st.mtime if st else None,
        )
        if cached is not None:
            return cached
        data = self.client.download_bytes(join_remote(self.drive, key), compress=True)
        self.cache.put_file_bytes(key, data, mtime=st.mtime if st else int(time.time()))
        return data

    def write_bytes_atomic(self, rel_path: str, data: bytes) -> None:
        key = normalize_rel_path(rel_path)
        if key == "/":
            raise PermissionError("Cannot overwrite root directory")
        self.client.upload_bytes(data, join_remote(self.drive, key), compress=True, atomic=True)
        self.cache.invalidate(key)

    def mkdir(self, rel_path: str, recursive: bool = False) -> None:
        key = normalize_rel_path(rel_path)
        self.client.mkdir(join_remote(self.drive, key), recursive=recursive)
        self.cache.invalidate(key)

    def delete(self, rel_path: str, recursive: bool = True) -> None:
        key = normalize_rel_path(rel_path)
        if key == "/":
            raise PermissionError("Cannot delete drive root")
        self.client.delete(join_remote(self.drive, key), recursive=recursive)
        self.cache.invalidate(key)

    def move(self, src_rel: str, dst_rel: str) -> None:
        skey = normalize_rel_path(src_rel)
        dkey = normalize_rel_path(dst_rel)
        self.client.rename_move(join_remote(self.drive, skey), join_remote(self.drive, dkey))
        self.cache.invalidate(skey)
        self.cache.invalidate(dkey)

    def copy(self, src_rel: str, dst_rel: str) -> None:
        skey = normalize_rel_path(src_rel)
        dkey = normalize_rel_path(dst_rel)
        self.client.copy(join_remote(self.drive, skey), join_remote(self.drive, dkey))
        self.cache.invalidate(dkey)


class _ThreadingWebDavHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], handler_cls, bridge: _BridgeBackend):
        self.bridge = bridge
        self.locks_lock = threading.Lock()
        self.locks: Dict[str, str] = {}
        super().__init__(server_address, handler_cls)


class _WebDavRequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _ThreadingWebDavHTTPServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args) -> None:
        # Keep stdout clean when embedded inside CLI/GUI
        return

    def _rel_from_path(self, raw_path: str) -> str:
        parsed = urllib.parse.urlsplit(raw_path)
        decoded = urllib.parse.unquote(parsed.path)
        return normalize_rel_path(decoded)

    def _send_empty(self, code: int, headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_bytes(self, code: int, body: bytes, content_type: str, headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size_hex = line.split(b";", 1)[0].strip()
                if not size_hex:
                    continue
                chunk_len = int(size_hex, 16)
                if chunk_len == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                out.extend(self.rfile.read(chunk_len))
                self.rfile.read(2)  # CRLF
            return bytes(out)
        cl = self.headers.get("Content-Length")
        if not cl:
            return b""
        n = max(0, int(cl))
        return self.rfile.read(n) if n > 0 else b""

    def _handle_err(self, exc: Exception) -> None:
        if isinstance(exc, PermissionError):
            self._send_empty(403)
        elif isinstance(exc, EfmCommandError):
            mapping = {
                ErrCode.NOT_FOUND: 404,
                ErrCode.ALREADY_EXISTS: 405,
                ErrCode.IS_DIR: 409,
                ErrCode.NOT_DIR: 409,
                ErrCode.NO_SPACE: 507,
                ErrCode.PERMISSION: 403,
                ErrCode.NOT_MOUNTED: 503,
            }
            self._send_empty(mapping.get(exc.code, 500))
        else:
            self._send_bytes(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")

    def do_OPTIONS(self) -> None:
        self._send_empty(
            200,
            {
                "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, PROPFIND, LOCK, UNLOCK",
                "DAV": "1, 2",
                "MS-Author-Via": "DAV",
                "Accept-Ranges": "bytes",
            },
        )

    def _propfind_response_xml(self, href_rel: str, entry: FileEntry) -> str:
        href = "/" if href_rel == "/" else urllib.parse.quote(href_rel, safe="/")
        if entry.is_dir and not href.endswith("/"):
            href += "/"
        name_txt = html.escape(entry.name if entry.name else self.server.bridge.drive.rstrip(":"))
        last_mod = _format_http_date(entry.mtime)
        etag = f'"{entry.mtime}-{entry.size}"'
        if entry.is_dir:
            res_type = "<D:resourcetype><D:collection/></D:resourcetype>"
            len_tag = ""
        else:
            res_type = "<D:resourcetype/>"
            len_tag = f"<D:getcontentlength>{entry.size}</D:getcontentlength>"
        return (
            "<D:response>"
            f"<D:href>{href}</D:href>"
            "<D:propstat><D:prop>"
            f"<D:displayname>{name_txt}</D:displayname>"
            f"{res_type}"
            f"{len_tag}"
            f"<D:getlastmodified>{last_mod}</D:getlastmodified>"
            f"<D:getetag>{etag}</D:getetag>"
            "</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status>"
            "</D:propstat>"
            "</D:response>"
        )

    def do_PROPFIND(self) -> None:
        self._read_request_body()
        try:
            rel = self._rel_from_path(self.path)
            entry = self.server.bridge.stat(rel)
            if entry is None:
                self._send_empty(404)
                return

            depth = (self.headers.get("Depth") or "1").strip().lower()
            responses = [self._propfind_response_xml(rel, entry)]
            if entry.is_dir and depth != "0":
                for child in self.server.bridge.list_dir(rel):
                    child_rel = f"/{child.name}" if rel == "/" else f"{rel}/{child.name}"
                    responses.append(self._propfind_response_xml(child_rel, child))

            xml_body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">'
                + "".join(responses)
                + "</D:multistatus>"
            ).encode("utf-8")
            self._send_bytes(207, xml_body, "application/xml; charset=utf-8")
        except Exception as exc:
            self._handle_err(exc)

    def _serve_get_or_head(self, send_body: bool) -> None:
        try:
            rel = self._rel_from_path(self.path)
            st = self.server.bridge.stat(rel)
            if st is None:
                self._send_empty(404)
                return
            if st.is_dir:
                entries = self.server.bridge.list_dir(rel)
                lines = [f"Index of {self.server.bridge.drive}{rel}\n"]
                for e in entries:
                    suffix = "/" if e.is_dir else f" ({e.size} B)"
                    lines.append(f"  {e.name}{suffix}")
                body = "\n".join(lines).encode("utf-8")
                if send_body:
                    self._send_bytes(200, body, "text/plain; charset=utf-8")
                else:
                    self._send_empty(200, {"Content-Type": "text/plain; charset=utf-8", "Content-Length": str(len(body))})
                return

            ctype, _ = mimetypes.guess_type(rel)
            ctype = ctype or "application/octet-stream"
            hdrs = {
                "Content-Type": ctype,
                "Accept-Ranges": "bytes",
                "Last-Modified": _format_http_date(st.mtime),
                "ETag": f'"{st.mtime}-{st.size}"',
            }
            if not send_body:
                self.send_response(200)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(st.size))
                self.send_header("Connection", "close")
                self.end_headers()
                return

            data = self.server.bridge.read_bytes(rel, st=st)
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                m = re.match(r"bytes=(\d*)-(\d*)", range_hdr.strip())
                if not m:
                    self._send_empty(416, {"Content-Range": f"bytes */{len(data)}"})
                    return
                s_str, e_str = m.groups()
                total = len(data)
                if total == 0:
                    self._send_empty(416, {"Content-Range": "bytes */0"})
                    return
                if s_str == "" and e_str != "":
                    count = min(total, int(e_str))
                    start = total - count
                    end = total - 1
                else:
                    start = int(s_str) if s_str else 0
                    end = min(total - 1, int(e_str)) if e_str else (total - 1)
                if start > end or start >= total:
                    self._send_empty(416, {"Content-Range": f"bytes */{total}"})
                    return
                part = data[start : end + 1]
                hdrs["Content-Range"] = f"bytes {start}-{end}/{total}"
                self._send_bytes(206, part, ctype, headers=hdrs)
                return

            self._send_bytes(200, data, ctype, headers=hdrs)
        except Exception as exc:
            self._handle_err(exc)

    def do_GET(self) -> None:
        self._serve_get_or_head(send_body=True)

    def do_HEAD(self) -> None:
        self._serve_get_or_head(send_body=False)

    def do_PUT(self) -> None:
        try:
            rel = self._rel_from_path(self.path)
            existed = self.server.bridge.stat(rel) is not None
            body = self._read_request_body()
            self.server.bridge.write_bytes_atomic(rel, body)
            self._send_empty(204 if existed else 201)
        except Exception as exc:
            self._handle_err(exc)

    def do_MKCOL(self) -> None:
        self._read_request_body()
        try:
            rel = self._rel_from_path(self.path)
            if rel == "/" or self.server.bridge.stat(rel) is not None:
                self._send_empty(405)
                return
            parent = posixpath.dirname(rel) or "/"
            parent_st = self.server.bridge.stat(parent)
            if parent_st is None or not parent_st.is_dir:
                self._send_empty(409)
                return
            self.server.bridge.mkdir(rel, recursive=False)
            self._send_empty(201)
        except Exception as exc:
            self._handle_err(exc)

    def do_DELETE(self) -> None:
        self._read_request_body()
        try:
            rel = self._rel_from_path(self.path)
            self.server.bridge.delete(rel, recursive=True)
            self._send_empty(204)
        except Exception as exc:
            self._handle_err(exc)

    def _do_move_or_copy(self, is_move: bool) -> None:
        self._read_request_body()
        dest_hdr = self.headers.get("Destination")
        if not dest_hdr:
            self._send_empty(400)
            return
        try:
            src_rel = self._rel_from_path(self.path)
            dst_rel = self._rel_from_path(dest_hdr)
            if src_rel == "/" or dst_rel == "/":
                self._send_empty(403)
                return
            if self.server.bridge.stat(src_rel) is None:
                self._send_empty(404)
                return
            overwrite = (self.headers.get("Overwrite") or "T").strip().upper() != "F"
            dst_existed = self.server.bridge.stat(dst_rel) is not None
            if dst_existed and not overwrite:
                self._send_empty(412)
                return
            if dst_existed and src_rel != dst_rel:
                self.server.bridge.delete(dst_rel, recursive=True)
            if is_move:
                self.server.bridge.move(src_rel, dst_rel)
            else:
                self.server.bridge.copy(src_rel, dst_rel)
            self._send_empty(204 if dst_existed else 201)
        except Exception as exc:
            self._handle_err(exc)

    def do_MOVE(self) -> None:
        self._do_move_or_copy(is_move=True)

    def do_COPY(self) -> None:
        self._do_move_or_copy(is_move=False)

    def do_LOCK(self) -> None:
        self._read_request_body()
        try:
            rel = self._rel_from_path(self.path)
            token = f"opaquelocktoken:{uuid.uuid4()}"
            with self.server.locks_lock:
                self.server.locks[token] = rel
            href = "/" if rel == "/" else urllib.parse.quote(rel, safe="/")
            xml_body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
                "<D:locktype><D:write/></D:locktype>"
                "<D:lockscope><D:exclusive/></D:lockscope>"
                "<D:depth>0</D:depth>"
                f"<D:lockroot><D:href>{href}</D:href></D:lockroot>"
                "<D:timeout>Second-600</D:timeout>"
                f"<D:locktoken><D:href>{token}</D:href></D:locktoken>"
                "</D:activelock></D:lockdiscovery></D:prop>"
            ).encode("utf-8")
            self._send_bytes(200, xml_body, "application/xml; charset=utf-8", {"Lock-Token": f"<{token}>"})
        except Exception as exc:
            self._handle_err(exc)

    def do_UNLOCK(self) -> None:
        self._read_request_body()
        token = (self.headers.get("Lock-Token") or "").strip().strip("<>")
        with self.server.locks_lock:
            self.server.locks.pop(token, None)
        self._send_empty(204)


def _try_build_wsgidav_app(bridge: _BridgeBackend):
    """Build a wsgidav WSGI app if wsgidav + cheroot are installed; else return None."""
    try:
        from cheroot import wsgi as cheroot_wsgi  # type: ignore  # noqa: F401
        from wsgidav.dav_provider import DAVCollection, DAVNonCollection, DAVProvider  # type: ignore
        from wsgidav.wsgidav_app import WsgiDAVApp  # type: ignore
    except ImportError:
        return None

    class _EfmFileResource(DAVNonCollection):
        def __init__(self, path: str, environ: dict, entry: FileEntry):
            super().__init__(path, environ)
            self._entry = entry
            self._write_buf: Optional[bytearray] = None

        def get_content_length(self) -> int:
            return self._entry.size

        def get_content_type(self) -> str:
            ct, _ = mimetypes.guess_type(self.path)
            return ct or "application/octet-stream"

        def get_last_modified(self) -> float:
            return float(self._entry.mtime or int(time.time()))

        def get_etag(self) -> str:
            return f"{self._entry.mtime}-{self._entry.size}"

        def support_etag(self) -> bool:
            return True

        def support_ranges(self) -> bool:
            return True

        def get_content(self):
            import io

            return io.BytesIO(bridge.read_bytes(self.path, st=self._entry))

        def begin_write(self, *, content_type=None):
            buf = bytearray()
            self._write_buf = buf

            class _Sink:
                def write(self, data: bytes) -> int:
                    buf.extend(data)
                    return len(data)

                def close(self) -> None:
                    bridge.write_bytes_atomic(self_outer.path, bytes(buf))

            self_outer = self
            return _Sink()

        def delete(self) -> None:
            bridge.delete(self.path, recursive=False)

        def copy_move_single(self, dest_path: str, *, is_move: bool) -> None:
            if is_move:
                bridge.move(self.path, dest_path)
            else:
                bridge.copy(self.path, dest_path)

    class _EfmCollection(DAVCollection):
        def get_member_names(self) -> List[str]:
            return [e.name for e in bridge.list_dir(self.path)]

        def get_member(self, name: str):
            sub = f"/{name}" if self.path == "/" else f"{self.path.rstrip('/')}/{name}"
            return self.provider.get_resource_inst(sub, self.environ)

        def create_empty_resource(self, name: str):
            sub = f"/{name}" if self.path == "/" else f"{self.path.rstrip('/')}/{name}"
            return _EfmFileResource(sub, self.environ, FileEntry(name=name, is_dir=False, size=0, mtime=int(time.time())))

        def create_collection(self, name: str) -> None:
            sub = f"/{name}" if self.path == "/" else f"{self.path.rstrip('/')}/{name}"
            bridge.mkdir(sub, recursive=False)

        def delete(self) -> None:
            bridge.delete(self.path, recursive=True)

        def copy_move_single(self, dest_path: str, *, is_move: bool) -> None:
            if is_move:
                bridge.move(self.path, dest_path)
            else:
                bridge.copy(self.path, dest_path)

    class _EfmDavProvider(DAVProvider):
        def get_resource_inst(self, path: str, environ: dict):
            rel = normalize_rel_path(path)
            st = bridge.stat(rel)
            if st is None:
                return None
            if st.is_dir:
                return _EfmCollection(rel, environ)
            return _EfmFileResource(rel, environ, st)

    config = {
        "provider_mapping": {"/": _EfmDavProvider()},
        "http_authenticator": {"domain_controller": None},
        "simple_dc": {"user_mapping": {"*": True}},
        "verbose": 0,
    }
    return WsgiDAVApp(config)


class WebDavServer:
    """Local HTTP/WebDAV bridge server exposing a device drive with TTL + LRU caching."""

    def __init__(
        self,
        client: EfmClient,
        drive: str = "sd0:",
        host: str = "127.0.0.1",
        port: int = 8088,
        cache_ttl: float = 5.0,
        max_read_cache_bytes: int = 256 * 1024,
        prefer_wsgidav: bool = True,
    ):
        self.client = client
        self.drive = normalize_drive(drive)
        self.host = host
        self._requested_port = int(port)
        self.port = int(port)
        self.cache = VirtualDriveCache(ttl_seconds=cache_ttl, max_file_bytes=max_read_cache_bytes)
        self.bridge = _BridgeBackend(client, self.drive, self.cache)
        self._prefer_wsgidav = prefer_wsgidav
        self.backend_name = "builtin-webdav"
        self._httpd: Optional[_ThreadingWebDavHTTPServer] = None
        self._cheroot_server = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        if self._running:
            return self.url

        wsgidav_app = _try_build_wsgidav_app(self.bridge) if self._prefer_wsgidav else None
        if wsgidav_app is not None:
            from cheroot import wsgi as cheroot_wsgi  # type: ignore

            srv = cheroot_wsgi.Server((self.host, self._requested_port), wsgidav_app, numthreads=8)
            srv.prepare()
            self.port = srv.bind_addr[1]
            self.backend_name = "wsgidav"
            self._cheroot_server = srv
            self._running = True
            self._thread = threading.Thread(target=srv.serve, name="EfmWsgiDav", daemon=True)
            self._thread.start()
            return self.url

        httpd = _ThreadingWebDavHTTPServer((self.host, self._requested_port), _WebDavRequestHandler, self.bridge)
        self.port = int(httpd.server_address[1])
        self.backend_name = "builtin-webdav"
        self._httpd = httpd
        self._running = True
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, name="EfmWebDav", daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self._running = False
        if self._cheroot_server is not None:
            try:
                self._cheroot_server.stop()
            except Exception:
                pass
            self._cheroot_server = None
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def mount_windows(self, drive_letter: str = "Z:") -> Tuple[bool, str]:
        letter = drive_letter.strip().rstrip("\\/")
        if len(letter) == 1:
            letter += ":"
        if sys.platform != "win32":
            return False, "Windows drive letter mounting requires win32."
        proc = subprocess.run(
            ["net", "use", letter, self.url],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return True, f"Mounted {self.drive} at {letter} ({self.url})"
        msg = (proc.stderr or proc.stdout or "").strip()
        return False, (
            f"net use failed ({msg}). Make sure Windows 'WebClient' service is running "
            f"(PowerShell Admin: Start-Service WebClient), or connect to {self.url}."
        )

    def unmount_windows(self, drive_letter: str = "Z:") -> Tuple[bool, str]:
        letter = drive_letter.strip().rstrip("\\/")
        if len(letter) == 1:
            letter += ":"
        if sys.platform != "win32":
            return False, "Windows drive letter unmounting requires win32."
        proc = subprocess.run(
            ["net", "use", letter, "/delete", "/y"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        msg = (proc.stderr or proc.stdout or "").strip()
        return proc.returncode == 0, msg or f"Unmounted {letter}"

    def mount_instructions(self, mount_point: Optional[str] = None) -> str:
        mp = mount_point or ("Z:" if sys.platform == "win32" else "/mnt/efm")
        return (
            f"WebDAV Server ({self.backend_name}) running for {self.drive} at {self.url}\n"
            f"  Windows (CMD/Explorer): net use {mp} {self.url}\n"
            f"  Linux (davfs2/GNOME)  : sudo mount -t davfs {self.url} {mp}\n"
            f"  macOS (Finder/CLI)    : mount_webdav {self.url} {mp}"
        )


def is_fuse_available() -> bool:
    for mod in ("refuse.highlevel", "fuse"):
        try:
            __import__(mod)
            return True
        except ImportError:
            continue
    return False


class FuseDriveServer:
    """Optional FUSE / WinFsp filesystem mount backed by EfmClient + VirtualDriveCache."""

    def __init__(
        self,
        client: EfmClient,
        drive: str = "sd0:",
        mount_point: str = "Z:",
        cache_ttl: float = 5.0,
    ):
        self.client = client
        self.drive = normalize_drive(drive)
        self.mount_point = mount_point
        self.cache = VirtualDriveCache(ttl_seconds=cache_ttl)
        self.bridge = _BridgeBackend(client, self.drive, self.cache)
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> str:
        fuse_mod = None
        for mod_name in ("refuse.highlevel", "fuse"):
            try:
                fuse_mod = __import__(mod_name, fromlist=["FUSE", "FuseOSError", "Operations"])
                break
            except ImportError:
                continue
        if fuse_mod is None:
            raise RuntimeError(
                "FUSE backend requires 'refuse' or 'fusepy' (plus WinFsp on Windows). "
                "Install optional extras or run with '--backend webdav'."
            )

        FUSE = fuse_mod.FUSE
        FuseOSError = fuse_mod.FuseOSError
        Operations = fuse_mod.Operations
        import errno
        import stat as pystat

        bridge = self.bridge

        class _EfmFuseOps(Operations):
            def __init__(self) -> None:
                self._fd_seq = 10
                self._dirty: Dict[int, Tuple[str, bytearray]] = {}
                self._lock = threading.Lock()

            def getattr(self, path: str, fh=None):
                st = bridge.stat(path)
                if st is None:
                    raise FuseOSError(errno.ENOENT)
                now = float(st.mtime or time.time())
                mode = (pystat.S_IFDIR | 0o755) if st.is_dir else (pystat.S_IFREG | 0o644)
                return {
                    "st_mode": mode,
                    "st_nlink": 2 if st.is_dir else 1,
                    "st_size": 0 if st.is_dir else st.size,
                    "st_ctime": now,
                    "st_mtime": now,
                    "st_atime": now,
                }

            def readdir(self, path: str, fh):
                yield "."
                yield ".."
                for entry in bridge.list_dir(path):
                    yield entry.name

            def open(self, path: str, flags: int):
                with self._lock:
                    self._fd_seq += 1
                    fd = self._fd_seq
                    if flags & (os.O_WRONLY | os.O_RDWR):
                        buf = bytearray() if (flags & os.O_TRUNC) else bytearray(bridge.read_bytes(path))
                        self._dirty[fd] = (path, buf)
                    return fd

            def create(self, path: str, mode: int, fi=None):
                bridge.write_bytes_atomic(path, b"")
                with self._lock:
                    self._fd_seq += 1
                    fd = self._fd_seq
                    self._dirty[fd] = (path, bytearray())
                    return fd

            def read(self, path: str, length: int, offset: int, fh):
                with self._lock:
                    if fh in self._dirty:
                        data = bytes(self._dirty[fh][1])
                        return data[offset : offset + length]
                data = bridge.read_bytes(path)
                return data[offset : offset + length]

            def write(self, path: str, data: bytes, offset: int, fh):
                with self._lock:
                    if fh not in self._dirty:
                        existing = bridge.read_bytes(path) if bridge.stat(path) else b""
                        self._dirty[fh] = (path, bytearray(existing))
                    buf = self._dirty[fh][1]
                    if offset > len(buf):
                        buf.extend(b"\x00" * (offset - len(buf)))
                    buf[offset : offset + len(data)] = data
                    return len(data)

            def truncate(self, path: str, length: int, fh=None):
                if fh is not None and fh in self._dirty:
                    buf = self._dirty[fh][1]
                    if length < len(buf):
                        del buf[length:]
                    elif length > len(buf):
                        buf.extend(b"\x00" * (length - len(buf)))
                else:
                    old = bridge.read_bytes(path)
                    new_data = old[:length].ljust(length, b"\x00")
                    bridge.write_bytes_atomic(path, new_data)

            def flush(self, path: str, fh):
                with self._lock:
                    item = self._dirty.get(fh)
                if item is not None:
                    bridge.write_bytes_atomic(item[0], bytes(item[1]))

            def release(self, path: str, fh):
                with self._lock:
                    item = self._dirty.pop(fh, None)
                if item is not None:
                    bridge.write_bytes_atomic(item[0], bytes(item[1]))

            def mkdir(self, path: str, mode: int):
                bridge.mkdir(path, recursive=False)

            def unlink(self, path: str):
                bridge.delete(path, recursive=False)

            def rmdir(self, path: str):
                bridge.delete(path, recursive=True)

            def rename(self, old: str, new: str):
                bridge.move(old, new)

        def _run() -> None:
            FUSE(_EfmFuseOps(), self.mount_point, nothreads=False, foreground=True)

        self._running = True
        self._thread = threading.Thread(target=_run, name="EfmFuseDrive", daemon=True)
        self._thread.start()
        return self.mount_point

    def stop(self) -> None:
        self._running = False
        if sys.platform != "win32":
            for cmd in (["fusermount", "-u", self.mount_point], ["umount", self.mount_point]):
                try:
                    subprocess.run(cmd, capture_output=True, timeout=5)
                    break
                except Exception:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
