"""Read-only bearer-token bundle server handler (SD §6.2, §6.5, §6.6, §7.2)."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from urllib.parse import unquote

from .bundle import RAW_ARCHIVE_NAME, BundleIntegrityError, BundleRawReader

logger = logging.getLogger("collector_stack.bundle_server")

# What Caddy's file_server sends for a loose raw file, so a file keeps its Content-Type once it is packed.
_RAW_CONTENT_TYPES = {
    ".json": "application/json",
    ".html": "text/html; charset=utf-8",
    ".xml": "text/xml; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".zip": "application/zip",
    ".xls": "application/vnd.ms-excel",
    ".pdf": "application/pdf",
}


@dataclass(frozen=True)
class BundleHttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class ReadOnlyBundleServer:
    """Serves /status.json and /bundles/* read-only behind a constant-time bearer token check."""

    SECURITY_HEADERS = {
        "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }

    def __init__(self, root_dir: Path | str, *, bearer_token: str) -> None:
        token = str(bearer_token or "").strip()
        if len(token) < 16 or token.lower() in {"changeme", "placeholder", "default"}:
            raise ValueError("collector bundle server requires a strong bearer token (>= 16 chars)")
        self.root_dir = Path(root_dir).resolve()
        self._expected_auth = f"Bearer {token}".encode("utf-8")
        self._last_reader: tuple[object, BundleRawReader] | None = None

    def _raw_reader(self, bundle_dir: Path) -> BundleRawReader:
        """Keep the last bundle's reader open: intake asks for a bundle's files one after another, and
        parsing the archive index again for each of thousands of files would be quadratic."""
        try:
            stat = (bundle_dir / RAW_ARCHIVE_NAME).stat()
            key: object = (bundle_dir, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except (FileNotFoundError, NotADirectoryError):
            return BundleRawReader(bundle_dir)
        last = self._last_reader
        if last is None or last[0] != key:
            # The replaced reader is closed when its last user drops it, never under a concurrent read.
            last = self._last_reader = (key, BundleRawReader(bundle_dir))
        return last[1]

    def _not_found(self) -> BundleHttpResponse:
        return BundleHttpResponse(
            status_code=404,
            headers=self.SECURITY_HEADERS,
            body=b'{"error":"not_found"}\n',
        )

    def handle_request(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
    ) -> BundleHttpResponse:
        verb = str(method or "").upper()
        if verb not in {"GET", "HEAD"}:
            return BundleHttpResponse(
                status_code=405,
                headers={**self.SECURITY_HEADERS, "Allow": "GET, HEAD"},
                body=b'{"error":"method_not_allowed_read_only"}\n',
            )

        hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        supplied_auth = hdrs.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(supplied_auth, self._expected_auth):
            return BundleHttpResponse(
                status_code=401,
                headers={**self.SECURITY_HEADERS, "WWW-Authenticate": 'Bearer realm="collector-bundles"'},
                body=b'{"error":"unauthorized"}\n',
            )

        clean_path = str(path or "").split("?", 1)[0].strip()
        posix = PurePosixPath(clean_path.lstrip("/"))
        if not posix.parts or ".." in posix.parts or "\x00" in clean_path:
            return BundleHttpResponse(
                status_code=403,
                headers=self.SECURITY_HEADERS,
                body=b'{"error":"forbidden_path"}\n',
            )

        if posix.as_posix() == "status.json":
            target = (self.root_dir / "status.json").resolve()
        elif posix.parts[0] == "bundles":
            target = (self.root_dir / posix.as_posix()).resolve()
        else:
            return self._not_found()

        # Dot names are unfinished archives or bundles being pruned; Caddy hides them too.
        hidden = any(part.startswith(".") for part in posix.parts)
        if hidden or not str(target).startswith(str(self.root_dir) + "/"):
            return self._not_found()

        is_raw = len(posix.parts) == 6 and posix.parts[4] == "raw"
        try:
            if is_raw:
                # bundles/<source>/<date>/<run>/raw/<file>: the loose file, else from the archive.
                raw, raw_path = self._raw_reader(target.parent.parent), f"raw/{target.name}"
                data = b"" if verb == "HEAD" else raw.read(raw_path)
                size = raw.size(raw_path) if verb == "HEAD" else len(data)
            elif target.is_file():
                data = b"" if verb == "HEAD" else target.read_bytes()
                size = target.stat().st_size if verb == "HEAD" else len(data)
            else:
                return self._not_found()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return self._not_found()
        except BundleIntegrityError as exc:
            # A damaged archive is not a missing file: say so instead of answering 404.
            logger.error("raw archive read failed: %s", exc)
            return BundleHttpResponse(
                status_code=500,
                headers=self.SECURITY_HEADERS,
                body=b'{"error":"raw_archive_unreadable"}\n',
            )

        content_type = "application/octet-stream"
        if is_raw:
            content_type = _RAW_CONTENT_TYPES.get(target.suffix, content_type)
        elif target.name.endswith(".json"):
            content_type = "application/json; charset=utf-8"
        elif target.name.endswith(".jsonl"):
            content_type = "application/x-ndjson; charset=utf-8"

        return BundleHttpResponse(
            status_code=200,
            headers={
                **self.SECURITY_HEADERS,
                "Content-Type": content_type,
                "Content-Length": str(size),
            },
            body=data,
        )


def make_http_server(bundle_server: ReadOnlyBundleServer, *, host: str, port: int) -> ThreadingHTTPServer:
    """Plain HTTP front for ReadOnlyBundleServer, meant for the internal network behind Caddy's TLS."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def _serve(self) -> None:
            path = unquote(self.path.split("?", 1)[0])
            response = bundle_server.handle_request(method=self.command, path=path, headers=dict(self.headers))
            self.send_response_only(response.status_code)
            for key, value in {"Content-Length": str(len(response.body)), **response.headers}.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response.body)

        def __getattr__(self, name: str) -> Any:
            # Every verb goes through handle_request, which answers 405 for anything but GET and HEAD.
            if name.startswith("do_"):
                return self._serve
            raise AttributeError(name)

        def log_message(self, format: str, *args: Any) -> None:
            """No per-request log line: one bundle is thousands of requests."""

    return ThreadingHTTPServer((host, port), Handler)
