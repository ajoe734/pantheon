"""Durable outbox/inbox storage for cross-service event delivery.

The primitives in this module deliberately keep transport policy out of domain
stores.  Producers persist a prepared event before committing the local state
transition, activate it after the transition, and reconcile prepared records on
worker startup.  Consumers persist the complete envelope with an inbox receipt
so exact retries are harmless and divergent replays fail closed.
"""

from __future__ import annotations

import codecs
import errno
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from services.foundation.outbox import (
    EventEnvelope,
    InboxReceipt,
    InboxReceiptStatus,
    OutboxRecord,
    OutboxRecordStatus,
)
from services.foundation.postgres_json_store import PostgresJsonOwnerStore
from services.foundation.serialization import sha256_checksum

try:  # pragma: no cover - fcntl is present on the Linux runtime.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


_STALE_TEMP_HEX = re.compile(r"^[0-9a-f]{8,32}$")
_STALE_TEMP_NAMED = re.compile(r"^[a-z0-9_]{8}$")
_JSON_WS_RE = re.compile(r"[ \t\r\n]*")
_JSON_STR_CHUNK_RE = re.compile(r'[^"\\\x00-\x1f]+')
_JSON_HEX4_RE = re.compile(r"^[0-9a-fA-F]{4}$")
ORPHAN_STALE_TEMP_MIN_AGE_SECONDS = 86400.0


def _is_stale_temp_candidate(
    name: str,
    candidate: str,
    legacy_names: tuple[str, ...] = (),
) -> bool:
    """Return True when ``candidate`` is a temp sibling belonging to ``name``."""

    if candidate == name or not (candidate.endswith(".tmp") or candidate in legacy_names):
        return False
    deterministic = (f"{name}.tmp", f".{name}.tmp", *legacy_names)
    if candidate in deterministic:
        return True
    stem = candidate[: -len(".tmp")] if candidate.endswith(".tmp") else candidate
    for base in (name, f".{name}"):
        prefix = f"{base}."
        if not stem.startswith(prefix):
            continue
        parts = stem[len(prefix):].split(".")
        if (_STALE_TEMP_HEX.match(parts[-1]) or _STALE_TEMP_NAMED.match(parts[-1])) and (
            len(parts) == 1 or (len(parts) == 2 and parts[0].isdigit())
        ):
            return True
    return False


def extract_stale_temp_target(
    candidate: str,
    allowed_target_re: re.Pattern[str],
) -> str | None:
    """Return the base target filename for a ``.tmp`` sibling if it matches ``allowed_target_re``.

    Strips an optional leading ``.``, the trailing ``.tmp``, and an optional
    ``.<8-32hex>``, ``.<pid>.<8-32hex>``, ``.<[a-z0-9_]{8}>``, or
    ``.<pid>.<[a-z0-9_]{8}>`` suffix. Confirms the candidate passes
    ``_is_stale_temp_candidate(target, candidate)``.
    """

    if not candidate.endswith(".tmp"):
        return None
    stem = candidate[: -len(".tmp")]
    bases = [stem]
    if stem.startswith("."):
        bases.append(stem[1:])
    for base in bases:
        candidates = [base]
        parts = base.split(".")
        if len(parts) >= 2 and (_STALE_TEMP_HEX.match(parts[-1]) or _STALE_TEMP_NAMED.match(parts[-1])):
            candidates.append(".".join(parts[:-1]))
            if len(parts) >= 3 and parts[-2].isdigit():
                candidates.append(".".join(parts[:-2]))
        for target in candidates:
            if (
                target
                and not target.startswith(".")
                and allowed_target_re.fullmatch(target)
                and _is_stale_temp_candidate(target, candidate)
            ):
                return target
    return None


def _open_regular_readonly(path: str | Path) -> tuple[int, os.stat_result] | None:
    """Open ``path`` read-only without blocking on FIFOs or following symlinks.

    Returns ``(fd, stat_result)`` only when ``path`` resolves to a regular file;
    otherwise closes any opened descriptor and returns ``None``.
    """
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, open_flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None
    return fd, info


class _StreamUnreadable(Exception):
    """Raised internally when a streaming read hits premature EOF or anomaly."""


def _stat_matches(cur: os.stat_result, baseline: os.stat_result) -> bool:
    """Return True if ``cur`` is a regular file matching ``baseline`` identity/metadata."""

    return (
        stat.S_ISREG(cur.st_mode)
        and cur.st_dev == baseline.st_dev
        and cur.st_ino == baseline.st_ino
        and cur.st_mode == baseline.st_mode
        and cur.st_mtime_ns == baseline.st_mtime_ns
        and cur.st_ctime_ns == baseline.st_ctime_ns
        and cur.st_size == baseline.st_size
    )


def _fd_stat_unchanged(fd: int, baseline: os.stat_result) -> bool:
    try:
        cur = os.fstat(fd)
    except OSError:
        return False
    return _stat_matches(cur, baseline)


def _read_exact(fd: int, count: int) -> tuple[str, bytes]:
    """Read exactly ``count`` bytes from ``fd``, looping across short reads.

    Returns ``("ok", data)`` only when all ``count`` bytes were read,
    ``("eof", partial)`` on premature EOF, or ``("error", b"")`` on ``OSError``
    or an impossible over-read.
    """

    if count <= 0:
        return ("ok", b"")
    buf = bytearray()
    while len(buf) < count:
        remaining = count - len(buf)
        try:
            chunk = os.read(fd, remaining)
        except OSError:
            return ("error", b"")
        if not chunk:
            return ("eof", bytes(buf))
        if len(chunk) > remaining:
            return ("error", b"")
        buf.extend(chunk)
    return ("ok", bytes(buf))


def files_byte_identical(
    path_a: str | Path,
    path_b: str | Path,
    *,
    chunk_size: int = 65536,
) -> bool:
    """Return True if both paths are regular non-symlink files with identical bytes."""

    opened_a = _open_regular_readonly(path_a)
    if opened_a is None:
        return False
    fd_a, stat_a = opened_a
    fd_b = -1
    try:
        opened_b = _open_regular_readonly(path_b)
        if opened_b is None:
            return False
        fd_b, stat_b = opened_b
        if stat_a.st_size != stat_b.st_size:
            return False
        step = max(4096, int(chunk_size))
        remaining = stat_a.st_size
        while remaining > 0:
            to_read = min(step, remaining)
            status_a, chunk_a = _read_exact(fd_a, to_read)
            status_b, chunk_b = _read_exact(fd_b, to_read)
            if status_a != "ok" or status_b != "ok" or chunk_a != chunk_b:
                return False
            remaining -= to_read
        if os.read(fd_a, 1) != b"" or os.read(fd_b, 1) != b"":
            return False
        return _fd_stat_unchanged(fd_a, stat_a) and _fd_stat_unchanged(fd_b, stat_b)
    except OSError:
        return False
    finally:
        if fd_b >= 0:
            os.close(fd_b)
        os.close(fd_a)


def inspect_json_object_file(
    path: str | Path,
    *,
    collect_top_level_keys: bool = False,
    max_keys: int = 100_000,
    require_object_values: bool = False,
    inspect_outbox_pending: bool = False,
    allow_concatenated_objects: bool = False,
    max_depth: int = 256,
    chunk_size: int = 65536,
) -> dict[str, Any]:
    """Stream-validate a JSON object file in O(1) RAM without loading the document.

    Returns a dict with ``status`` in ``{"valid", "invalid", "unreadable"}`` and
    ``document_count`` (number of consecutive root objects parsed when valid).
    When ``allow_concatenated_objects`` is True, consecutive whitespace-separated
    root JSON objects (``{...}{...}``) are accepted and every document is
    validated. Optional inspection flags extract only bounded metadata:
    - ``collect_top_level_keys``: returns ``keys`` (list[str]), ``has_duplicate_keys`` (bool)
    - ``require_object_values``: returns ``all_values_objects`` (bool)
    - ``inspect_outbox_pending``: returns ``schema_version`` (str | None),
      ``pending_empty`` (bool), and ``has_duplicate_keys`` (bool). Tracks all
      top-level keys in document 1 with bounded memory (at most
      ``min(max_keys, 1024)`` distinct keys, 4096-char per-key limit, and
      64 KiB total distinct key bytes; fails closed as ``"unreadable"`` if
      exceeded), setting ``has_duplicate_keys=True`` and ``pending_empty=False``
      on any duplicate top-level key.
    """

    def _result(
        status: str,
        *,
        keys: list[str] | None = None,
        has_duplicate_keys: bool = False,
        all_values_objects: bool = True,
        schema_version: str | None = None,
        pending_empty: bool = False,
        document_count: int = 0,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "keys": keys if keys is not None else [],
            "has_duplicate_keys": has_duplicate_keys,
            "all_values_objects": all_values_objects,
            "schema_version": schema_version,
            "pending_empty": pending_empty,
            "document_count": document_count,
        }

    opened = _open_regular_readonly(path)
    if opened is None:
        return _result("unreadable")
    fd, info = opened

    def _invalid_if_unchanged() -> dict[str, Any]:
        if not _fd_stat_unchanged(fd, info):
            return _result("unreadable")
        return _result("invalid")

    try:
        size = info.st_size
        if size == 0:
            if os.read(fd, 1) != b"":
                return _result("unreadable")
            return _invalid_if_unchanged()

        # O(1) fast-path boundary check before full streaming validation.
        edge = min(size, 4096)
        head_status, head = _read_exact(fd, edge)
        if head_status != "ok":
            return _result("unreadable")
        head_stripped = head.lstrip(b" \t\r\n")
        if head_stripped and head_stripped[0] != ord("{"):
            return _invalid_if_unchanged()
        if size > edge:
            os.lseek(fd, size - edge, os.SEEK_SET)
            tail_status, tail = _read_exact(fd, edge)
            if tail_status != "ok":
                return _result("unreadable")
        else:
            tail = head
        tail_stripped = tail.rstrip(b" \t\r\n")
        if tail_stripped and tail_stripped[-1] != ord("}"):
            return _invalid_if_unchanged()

        os.lseek(fd, 0, os.SEEK_SET)
        step = max(4096, int(chunk_size))
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        buf = ""
        pos = 0
        eof = False
        bytes_read = 0

        def refill() -> bool:
            nonlocal buf, pos, eof, bytes_read
            if eof:
                return False
            while True:
                raw = os.read(fd, step)
                if not raw:
                    if bytes_read != size or not _fd_stat_unchanged(fd, info):
                        raise _StreamUnreadable()
                    tail_text = decoder.decode(b"", final=True)
                    eof = True
                    buf = buf[pos:] + tail_text
                    pos = 0
                    return bool(tail_text)
                if len(raw) > step:
                    raise _StreamUnreadable()
                bytes_read += len(raw)
                if bytes_read > size:
                    raise _StreamUnreadable()
                text = decoder.decode(raw, final=False)
                if text:
                    buf = buf[pos:] + text
                    pos = 0
                    return True

        def skip_ws() -> None:
            nonlocal pos
            while True:
                match = _JSON_WS_RE.match(buf, pos)
                if match is not None:
                    pos = match.end()
                if pos < len(buf) or eof:
                    return
                refill()

        def ensure(count: int = 1) -> bool:
            while len(buf) - pos < count and not eof:
                refill()
            return len(buf) - pos >= count

        def read_string(capture_limit: int = 0) -> tuple[bool, str | None, bool]:
            """Consume a JSON string starting at opening ``"``.

            Returns ``(ok, captured_or_none, exceeded_limit)``.
            """
            nonlocal pos, has_lone_surrogate
            if not ensure(1) or buf[pos] != '"':
                return False, None, False
            pos += 1
            parts: list[str] | None = [] if capture_limit > 0 else None
            captured_len = 0
            exceeded = False
            while True:
                if pos >= len(buf) and not refill():
                    return False, None, exceeded
                match = _JSON_STR_CHUNK_RE.match(buf, pos)
                if match is not None:
                    end = match.end()
                    if parts is not None and not exceeded:
                        chunk_len = end - pos
                        if captured_len + chunk_len <= capture_limit:
                            parts.append(buf[pos:end])
                            captured_len += chunk_len
                        else:
                            exceeded = True
                            parts = None
                    pos = end
                    continue
                ch = buf[pos]
                if ch == '"':
                    pos += 1
                    return True, ("".join(parts) if parts is not None and not exceeded else None), exceeded
                if ch == "\\":
                    if not ensure(2):
                        return False, None, exceeded
                    esc = buf[pos + 1]
                    if esc in '"\\/bfnrt':
                        decoded_char = {
                            '"': '"',
                            "\\": "\\",
                            "/": "/",
                            "b": "\b",
                            "f": "\f",
                            "n": "\n",
                            "r": "\r",
                            "t": "\t",
                        }[esc]
                        pos += 2
                    elif esc == "u":
                        if not ensure(6):
                            return False, None, exceeded
                        hex_part = buf[pos + 2 : pos + 6]
                        if not _JSON_HEX4_RE.match(hex_part):
                            return False, None, exceeded
                        code = int(hex_part, 16)
                        pos += 6
                        if 0xD800 <= code <= 0xDBFF:
                            if (
                                ensure(6)
                                and buf[pos] == "\\"
                                and buf[pos + 1] == "u"
                                and _JSON_HEX4_RE.match(buf[pos + 2 : pos + 6])
                            ):
                                low = int(buf[pos + 2 : pos + 6], 16)
                                if 0xDC00 <= low <= 0xDFFF:
                                    decoded_char = chr(
                                        0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                                    )
                                    pos += 6
                                else:
                                    has_lone_surrogate = True
                                    decoded_char = chr(code)
                            else:
                                has_lone_surrogate = True
                                decoded_char = chr(code)
                        elif 0xDC00 <= code <= 0xDFFF:
                            has_lone_surrogate = True
                            decoded_char = chr(code)
                        else:
                            decoded_char = chr(code)
                    else:
                        return False, None, exceeded
                    if parts is not None and not exceeded:
                        if captured_len + 1 <= capture_limit:
                            parts.append(decoded_char)
                            captured_len += 1
                        else:
                            exceeded = True
                            parts = None
                    continue
                # Unescaped control character (< 0x20) is invalid in RFC 8259.
                return False, None, exceeded

        def read_number() -> bool:
            nonlocal pos
            if not ensure(1):
                return False
            if buf[pos] == "-":
                pos += 1
                if not ensure(1):
                    return False
            ch = buf[pos]
            if ch == "0":
                pos += 1
            elif "1" <= ch <= "9":
                pos += 1
                while ensure(1) and "0" <= buf[pos] <= "9":
                    pos += 1
            else:
                return False
            if ensure(1) and buf[pos] == ".":
                pos += 1
                if not ensure(1) or not ("0" <= buf[pos] <= "9"):
                    return False
                while ensure(1) and "0" <= buf[pos] <= "9":
                    pos += 1
            if ensure(1) and buf[pos] in "eE":
                pos += 1
                if ensure(1) and buf[pos] in "+-":
                    pos += 1
                if not ensure(1) or not ("0" <= buf[pos] <= "9"):
                    return False
                while ensure(1) and "0" <= buf[pos] <= "9":
                    pos += 1
            return True

        def read_literal(word: str) -> bool:
            nonlocal pos
            length = len(word)
            if not ensure(length) or buf[pos : pos + length] != word:
                return False
            pos += length
            return True

        # Iterative container stack: elements are
        #   ("obj", state) where state in {"first_or_end", "key", "colon", "val", "comma_or_end"}
        #   ("arr", state) where state in {"first_or_end", "val", "comma_or_end"}
        # Depth 1 is always the root object.
        keys: list[str] = []
        seen_keys: set[str] | None = set() if collect_top_level_keys else None
        has_duplicate_keys = False
        has_lone_surrogate = False
        all_values_objects = True
        schema_version: str | None = None
        seen_schema_version = 0
        pending_empty = False
        seen_pending = 0
        current_top_key: str | None = None
        capture_top_key = collect_top_level_keys or inspect_outbox_pending
        key_limit = 4096
        outbox_max_keys = min(max_keys, 1024)
        outbox_max_key_bytes = 64 * 1024
        document_count = 0

        skip_ws()
        if not ensure(1) or buf[pos] != "{":
            return _invalid_if_unchanged()

        while True:
            pos += 1
            document_count += 1
            if document_count > 1:
                schema_version = None
                pending_empty = False
            track_doc_keys = collect_top_level_keys or (
                inspect_outbox_pending and document_count == 1
            )
            doc_seen_keys: set[str] | None = set() if track_doc_keys else None
            doc_seen_key_bytes = 0
            current_top_key = None
            # Stack stores integer states per container for minimal overhead:
            #   > 0: object (1=first_or_end, 2=key, 3=colon, 4=val, 5=comma_or_end)
            #   < 0: array  (-1=first_or_end, -2=val, -3=comma_or_end)
            stack: list[int] = [1]

            while stack:
                skip_ws()
                if not ensure(1):
                    return _invalid_if_unchanged()
                st = stack[-1]
                ch = buf[pos]
                depth = len(stack)

                if st == 1 or st == 2:  # object expecting key (or '}' if st==1)
                    if ch == "}":
                        if st == 2:
                            return _invalid_if_unchanged()  # trailing comma
                        pos += 1
                        stack.pop()
                        if stack:
                            stack[-1] = 5 if stack[-1] > 0 else -3
                        continue
                    if ch != '"':
                        return _invalid_if_unchanged()
                    if depth == 1 and capture_top_key:
                        if track_doc_keys:
                            ok, key_val, exceeded = read_string(key_limit)
                            if not ok:
                                return _invalid_if_unchanged()
                            if exceeded or key_val is None:
                                return _result("unreadable")
                            assert doc_seen_keys is not None
                            if key_val in doc_seen_keys:
                                has_duplicate_keys = True
                                if inspect_outbox_pending and document_count == 1:
                                    pending_empty = False
                                    if key_val == "schema_version":
                                        schema_version = None
                            else:
                                if not collect_top_level_keys:
                                    key_bytes = len(key_val.encode("utf-8", errors="surrogatepass"))
                                    if (
                                        len(doc_seen_keys) >= outbox_max_keys
                                        or doc_seen_key_bytes + key_bytes > outbox_max_key_bytes
                                    ):
                                        return _result("unreadable")
                                    doc_seen_key_bytes += key_bytes
                                doc_seen_keys.add(key_val)
                            if collect_top_level_keys:
                                assert seen_keys is not None
                                if key_val not in seen_keys:
                                    if len(keys) >= max_keys:
                                        return _result("unreadable")
                                    seen_keys.add(key_val)
                                    keys.append(key_val)
                            if inspect_outbox_pending and document_count == 1:
                                if key_val == "schema_version":
                                    seen_schema_version += 1
                                    if seen_schema_version > 1:
                                        schema_version = None
                                elif key_val == "pending":
                                    seen_pending += 1
                                    if seen_pending > 1:
                                        pending_empty = False
                            current_top_key = key_val
                        else:
                            ok, _, _ = read_string(0)
                            if not ok:
                                return _invalid_if_unchanged()
                            current_top_key = None
                    else:
                        ok, _, _ = read_string(0)
                        if not ok:
                            return _invalid_if_unchanged()
                    stack[-1] = 3
                    continue

                if st == 3:  # object expecting ':'
                    if ch != ":":
                        return _invalid_if_unchanged()
                    pos += 1
                    stack[-1] = 4
                    continue

                if st == 5:  # object expecting ',' or '}'
                    if ch == ",":
                        pos += 1
                        stack[-1] = 2
                        continue
                    if ch == "}":
                        pos += 1
                        stack.pop()
                        if stack:
                            stack[-1] = 5 if stack[-1] > 0 else -3
                        continue
                    return _invalid_if_unchanged()

                if st == -3:  # array expecting ',' or ']'
                    if ch == ",":
                        pos += 1
                        stack[-1] = -2
                        continue
                    if ch == "]":
                        pos += 1
                        stack.pop()
                        if stack:
                            stack[-1] = 5 if stack[-1] > 0 else -3
                        continue
                    return _invalid_if_unchanged()

                if st == -1 and ch == "]":  # empty array
                    pos += 1
                    stack.pop()
                    if stack:
                        stack[-1] = 5 if stack[-1] > 0 else -3
                    continue

                # Expecting a JSON value (st == 4, st == -1, st == -2)
                if depth == 1 and st == 4 and require_object_values and ch != "{":
                    all_values_objects = False

                if ch == "{":
                    if depth >= max_depth:
                        return _result("unreadable")
                    pos += 1
                    stack[-1] = 5 if st > 0 else -3
                    stack.append(1)
                    if depth == 1 and st == 4 and inspect_outbox_pending and document_count == 1:
                        if current_top_key == "schema_version":
                            schema_version = None
                        elif current_top_key == "pending":
                            pending_empty = False
                    continue

                if ch == "[":
                    if depth >= max_depth:
                        return _result("unreadable")
                    pos += 1
                    if (
                        depth == 1
                        and st == 4
                        and inspect_outbox_pending
                        and document_count == 1
                        and current_top_key == "pending"
                    ):
                        skip_ws()
                        if not ensure(1):
                            return _invalid_if_unchanged()
                        if buf[pos] == "]":
                            if not has_duplicate_keys and seen_pending == 1:
                                pending_empty = True
                            pos += 1
                            stack[-1] = 5
                            continue
                        pending_empty = False
                    stack[-1] = 5 if st > 0 else -3
                    stack.append(-1)
                    continue

                if ch == '"':
                    want_sv = (
                        depth == 1
                        and st == 4
                        and inspect_outbox_pending
                        and document_count == 1
                        and current_top_key == "schema_version"
                    )
                    ok, str_val, exceeded = read_string(128 if want_sv else 0)
                    if not ok:
                        return _invalid_if_unchanged()
                    if want_sv:
                        if not exceeded and seen_schema_version == 1:
                            schema_version = str_val
                        else:
                            schema_version = None
                elif ch == "t":
                    if not read_literal("true"):
                        return _invalid_if_unchanged()
                elif ch == "f":
                    if not read_literal("false"):
                        return _invalid_if_unchanged()
                elif ch == "n":
                    if not read_literal("null"):
                        return _invalid_if_unchanged()
                elif ch == "-" or "0" <= ch <= "9":
                    if not read_number():
                        return _invalid_if_unchanged()
                else:
                    return _invalid_if_unchanged()

                if depth == 1 and st == 4 and inspect_outbox_pending and document_count == 1:
                    if current_top_key == "pending":
                        pending_empty = False
                    elif current_top_key == "schema_version" and ch != '"':
                        schema_version = None

                stack[-1] = 5 if st > 0 else -3

            skip_ws()
            if not ensure(1):
                break
            if not allow_concatenated_objects or buf[pos] != "{":
                return _invalid_if_unchanged()

        if not eof or bytes_read != size or not _fd_stat_unchanged(fd, info):
            return _result("unreadable")

        if has_lone_surrogate:
            return _result(
                "unreadable",
                keys=keys if collect_top_level_keys else None,
                has_duplicate_keys=has_duplicate_keys,
                all_values_objects=all_values_objects,
                schema_version=None,
                pending_empty=False,
                document_count=document_count,
            )

        return _result(
            "valid",
            keys=keys if collect_top_level_keys else None,
            has_duplicate_keys=has_duplicate_keys,
            all_values_objects=all_values_objects,
            schema_version=schema_version if document_count == 1 else None,
            pending_empty=(
                pending_empty
                if (document_count == 1 and not has_duplicate_keys)
                else False
            ),
            document_count=document_count,
        )
    except _StreamUnreadable:
        return _result("unreadable")
    except UnicodeDecodeError:
        return _invalid_if_unchanged()
    except OSError:
        return _result("unreadable")
    finally:
        os.close(fd)


def classify_json_object_file(
    path: str | Path,
    *,
    allow_concatenated_objects: bool = False,
) -> str:
    """Return ``'valid'``, ``'invalid'``, or ``'unreadable'`` using O(1)-RAM streaming."""

    return str(
        inspect_json_object_file(
            path,
            allow_concatenated_objects=allow_concatenated_objects,
        )["status"]
    )


def json_values_equal(left: Any, right: Any) -> bool:
    """Strict JSON equality: rejects bool/int conflation while preserving 1 == 1.0."""

    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if len(left) != len(right):
            return False
        return all(k in right and json_values_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(json_values_equal(a, b) for a, b in zip(left, right))
    return left == right


def verify_json_object_entries(
    path: str | Path,
    batch_verifier: Callable[[list[tuple[str, dict[str, Any]]]], bool],
    *,
    expected_stat: os.stat_result | None = None,
    batch_size: int = 100,
    max_batch_bytes: int = 2 * 1024 * 1024,
    max_record_bytes: int = 2 * 1024 * 1024,
    max_keys: int = 100_000,
    max_key_index_bytes: int = 4 * 1024 * 1024,
    max_depth: int = 256,
    allow_concatenated_objects: bool = False,
    chunk_size: int = 65536,
) -> tuple[str, int]:
    """Stream a JSON object-of-objects file and verify entries in bounded batches.

    Returns ``(status, verified_count)`` where ``status`` is ``'verified'`` only
    when the entire file is strict RFC 8259 JSON (no duplicate keys at any depth
    within a document, no NaN/Infinity, every top-level value is an object) and
    every batch passed ``batch_verifier``. When ``allow_concatenated_objects`` is
    True, consecutive root JSON objects are validated in a bounded two-pass flow
    with last-document-wins semantics for cross-document duplicate keys. Any
    anomaly fails closed with a descriptive status: ``'unreadable'``,
    ``'changed'``, ``'invalid'``, ``'duplicate_key'``, ``'limit_exceeded'``,
    ``'mismatch'``, or ``'error'``.
    """

    def _reject_constant(_value: str) -> Any:
        raise ValueError("non-standard JSON constant")

    def _parse_finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("non-finite JSON number")
        return parsed

    def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError("duplicate key")
            obj[k] = v
        return obj

    strict_decoder = json.JSONDecoder(
        parse_constant=_reject_constant,
        parse_float=_parse_finite_float,
        object_pairs_hook=_reject_duplicate_keys,
    )

    opened = _open_regular_readonly(path)
    if opened is None:
        return ("unreadable", 0)
    fd, info = opened

    class _StreamChanged(Exception):
        """Raised internally when the file changes during streaming verification."""

    verified = 0
    baseline_stat = expected_stat if expected_stat is not None else info

    def _stat_unchanged() -> bool:
        return _fd_stat_unchanged(fd, baseline_stat)

    def _invalid_if_unchanged(count: int) -> tuple[str, int]:
        if not _stat_unchanged():
            return ("changed", count)
        return ("invalid", count)

    def _finish_status(status: str, count: int) -> tuple[str, int]:
        if status == "invalid":
            return _invalid_if_unchanged(count)
        return (status, count)

    try:
        if expected_stat is not None and not _stat_matches(info, expected_stat):
            return ("changed", 0)
        expected_size = baseline_stat.st_size
        if info.st_size == 0:
            if os.read(fd, 1) != b"":
                return ("changed", 0)
            return _invalid_if_unchanged(0)

        step = max(4096, int(chunk_size))
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        buf = ""
        pos = 0
        eof = False
        bytes_read = 0

        def reset_stream() -> None:
            nonlocal decoder, buf, pos, eof, bytes_read
            os.lseek(fd, 0, os.SEEK_SET)
            decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
            buf = ""
            pos = 0
            eof = False
            bytes_read = 0

        def refill() -> bool:
            nonlocal buf, pos, eof, bytes_read
            if eof:
                return False
            while True:
                raw = os.read(fd, step)
                if not raw:
                    if not _stat_unchanged():
                        raise _StreamChanged()
                    if bytes_read != expected_size:
                        raise _StreamUnreadable()
                    tail_text = decoder.decode(b"", final=True)
                    eof = True
                    buf = buf[pos:] + tail_text
                    pos = 0
                    return bool(tail_text)
                if len(raw) > step:
                    raise _StreamUnreadable()
                bytes_read += len(raw)
                if bytes_read > expected_size:
                    if not _stat_unchanged():
                        raise _StreamChanged()
                    raise _StreamUnreadable()
                text = decoder.decode(raw, final=False)
                if text:
                    buf = buf[pos:] + text
                    pos = 0
                    return True

        def skip_ws() -> None:
            nonlocal pos
            while True:
                match = _JSON_WS_RE.match(buf, pos)
                if match is not None:
                    pos = match.end()
                if pos < len(buf) or eof:
                    return
                refill()

        def ensure(count: int = 1) -> bool:
            while len(buf) - pos < count and not eof:
                refill()
            return len(buf) - pos >= count

        def read_key(limit: int = 4096) -> tuple[str, str | None]:
            nonlocal pos
            if not ensure(1) or buf[pos] != '"':
                return ("invalid", None)
            pos += 1
            parts: list[str] = []
            captured_len = 0
            while True:
                if pos >= len(buf) and not refill():
                    return ("invalid", None)
                match = _JSON_STR_CHUNK_RE.match(buf, pos)
                if match is not None:
                    end = match.end()
                    chunk_len = end - pos
                    if captured_len + chunk_len > limit:
                        return ("limit_exceeded", None)
                    parts.append(buf[pos:end])
                    captured_len += chunk_len
                    pos = end
                    continue
                ch = buf[pos]
                if ch == '"':
                    pos += 1
                    return ("ok", "".join(parts))
                if ch == "\\":
                    if not ensure(2):
                        return ("invalid", None)
                    esc = buf[pos + 1]
                    if esc in '"\\/bfnrt':
                        decoded_char = {
                            '"': '"',
                            "\\": "\\",
                            "/": "/",
                            "b": "\b",
                            "f": "\f",
                            "n": "\n",
                            "r": "\r",
                            "t": "\t",
                        }[esc]
                        pos += 2
                    elif esc == "u":
                        if not ensure(6):
                            return ("invalid", None)
                        hex_part = buf[pos + 2 : pos + 6]
                        if not _JSON_HEX4_RE.match(hex_part):
                            return ("invalid", None)
                        code = int(hex_part, 16)
                        pos += 6
                        if 0xD800 <= code <= 0xDBFF:
                            if ensure(2) and buf[pos] == "\\" and buf[pos + 1] == "u":
                                if not ensure(6) or not _JSON_HEX4_RE.match(
                                    buf[pos + 2 : pos + 6]
                                ):
                                    return ("invalid", None)
                                low = int(buf[pos + 2 : pos + 6], 16)
                                if 0xDC00 <= low <= 0xDFFF:
                                    decoded_char = chr(
                                        0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                                    )
                                    pos += 6
                                else:
                                    return ("unreadable", None)
                            else:
                                return ("unreadable", None)
                        elif 0xDC00 <= code <= 0xDFFF:
                            return ("unreadable", None)
                        else:
                            decoded_char = chr(code)
                    else:
                        return ("invalid", None)
                    if captured_len + 1 > limit:
                        return ("limit_exceeded", None)
                    parts.append(decoded_char)
                    captured_len += 1
                    continue
                return ("invalid", None)

        def read_raw_object() -> tuple[str, str | None, int]:
            nonlocal pos
            if not ensure(1) or buf[pos] != "{":
                return ("invalid", None, 0)
            parts: list[str] = ["{"]
            byte_len = 1
            pos += 1
            depth = 1
            in_string = False

            def _append(segment: str) -> bool:
                nonlocal byte_len
                if not segment:
                    return True
                seg_bytes = len(segment.encode("utf-8"))
                if byte_len + seg_bytes > max_record_bytes:
                    return False
                parts.append(segment)
                byte_len += seg_bytes
                return True

            while depth > 0:
                if pos >= len(buf) and not refill():
                    return ("invalid", None, 0)
                if in_string:
                    match = _JSON_STR_CHUNK_RE.match(buf, pos)
                    if match is not None:
                        end = match.end()
                        if not _append(buf[pos:end]):
                            return ("limit_exceeded", None, 0)
                        pos = end
                        continue
                    ch = buf[pos]
                    if ch == '"':
                        if not _append('"'):
                            return ("limit_exceeded", None, 0)
                        pos += 1
                        in_string = False
                        continue
                    if ch == "\\":
                        if not ensure(2):
                            return ("invalid", None, 0)
                        esc = buf[pos + 1]
                        if esc == "u":
                            if not ensure(6):
                                return ("invalid", None, 0)
                            if not _append(buf[pos : pos + 6]):
                                return ("limit_exceeded", None, 0)
                            pos += 6
                        else:
                            if not _append(buf[pos : pos + 2]):
                                return ("limit_exceeded", None, 0)
                            pos += 2
                        continue
                    # Unescaped control character (< 0x20) is invalid in RFC 8259.
                    return ("invalid", None, 0)

                start = pos
                buf_len = len(buf)
                while pos < buf_len:
                    ch = buf[pos]
                    if ch == '"':
                        if not _append(buf[start:pos + 1]):
                            return ("limit_exceeded", None, 0)
                        pos += 1
                        in_string = True
                        break
                    if ch == "{" or ch == "[":
                        depth += 1
                        if depth > max_depth:
                            return ("limit_exceeded", None, 0)
                        pos += 1
                        continue
                    if ch == "}" or ch == "]":
                        depth -= 1
                        pos += 1
                        if depth == 0:
                            if ch != "}":
                                return ("invalid", None, 0)
                            if not _append(buf[start:pos]):
                                return ("limit_exceeded", None, 0)
                            return ("ok", "".join(parts), byte_len)
                        continue
                    pos += 1
                else:
                    if not _append(buf[start:pos]):
                        return ("limit_exceeded", None, 0)
            return ("invalid", None, 0)

        def flush_batch() -> tuple[str, int] | None:
            nonlocal verified, batch_bytes
            if not batch:
                return None
            try:
                ok = batch_verifier(batch)
            except Exception:
                return ("error", verified)
            if ok is not True:
                return ("mismatch", verified)
            verified += len(batch)
            batch.clear()
            batch_bytes = 0
            return None

        def _parse_entry() -> tuple[str, str | None, str | None, int]:
            key_status, key = read_key(4096)
            if key_status != "ok" or key is None:
                return (key_status, None, None, 0)
            skip_ws()
            if not ensure(1) or buf[pos] != ":":
                return ("invalid", None, None, 0)
            pos_local = pos + 1
            _set_pos(pos_local)
            skip_ws()
            if not ensure(1) or buf[pos] != "{":
                return ("invalid", None, None, 0)
            raw_status, raw_obj, raw_len = read_raw_object()
            if raw_status != "ok" or raw_obj is None:
                return (raw_status, None, None, 0)
            return ("ok", key, raw_obj, raw_len)

        def _set_pos(new_pos: int) -> None:
            nonlocal pos
            pos = new_pos

        def _decode_strict_object(raw_obj: str) -> tuple[str, dict[str, Any] | None]:
            try:
                parsed_obj = strict_decoder.decode(raw_obj)
            except ValueError as exc:
                if "duplicate key" in str(exc):
                    return ("duplicate_key", None)
                return ("invalid", None)
            if not isinstance(parsed_obj, dict):
                return ("invalid", None)
            return ("ok", parsed_obj)

        eff_batch_size = max(1, int(batch_size))
        eff_max_batch_bytes = max(1, int(max_batch_bytes))
        batch: list[tuple[str, dict[str, Any]]] = []
        batch_bytes = 0

        if not allow_concatenated_objects:
            skip_ws()
            if not ensure(1) or buf[pos] != "{":
                return _invalid_if_unchanged(0)
            pos += 1

            seen_keys: set[str] = set()
            key_index_bytes = 0
            expect_first = True

            while True:
                skip_ws()
                if not ensure(1):
                    return _invalid_if_unchanged(verified)
                if buf[pos] == "}":
                    if not expect_first:
                        return _invalid_if_unchanged(verified)  # trailing comma
                    pos += 1
                    break
                entry_status, key, raw_obj, raw_len = _parse_entry()
                if entry_status != "ok" or key is None or raw_obj is None:
                    return _finish_status(entry_status, verified)
                if key in seen_keys:
                    return ("duplicate_key", verified)
                key_bytes = len(key.encode("utf-8", errors="surrogatepass"))
                if len(seen_keys) >= max_keys or key_index_bytes + key_bytes > max_key_index_bytes:
                    return ("limit_exceeded", verified)
                seen_keys.add(key)
                key_index_bytes += key_bytes

                dec_status, parsed_obj = _decode_strict_object(raw_obj)
                if dec_status != "ok" or parsed_obj is None:
                    return _finish_status(dec_status, verified)

                batch.append((key, parsed_obj))
                batch_bytes += raw_len
                if len(batch) >= eff_batch_size or batch_bytes >= eff_max_batch_bytes:
                    err = flush_batch()
                    if err is not None:
                        return err

                skip_ws()
                if not ensure(1):
                    return _invalid_if_unchanged(verified)
                ch = buf[pos]
                if ch == ",":
                    pos += 1
                    expect_first = False
                    continue
                if ch == "}":
                    pos += 1
                    break
                return _invalid_if_unchanged(verified)

            skip_ws()
            if ensure(1):
                return _invalid_if_unchanged(verified)  # trailing content after root object

            err = flush_batch()
            if err is not None:
                return err
            if not _stat_unchanged():
                return ("changed", verified)
            if not eof or bytes_read != expected_size:
                return ("unreadable", verified)
            return ("verified", verified)

        # Bounded two-pass last-wins verification for concatenated JSON maps.
        # Pass 1 validates every document strictly (including overridden earlier
        # entries) and records the last document index for each top-level key.
        skip_ws()
        if not ensure(1) or buf[pos] != "{":
            return _invalid_if_unchanged(0)

        last_doc_for_key: dict[str, int] = {}
        key_index_bytes = 0
        doc_idx = 0

        while True:
            pos += 1
            expect_first = True
            while True:
                skip_ws()
                if not ensure(1):
                    return _invalid_if_unchanged(0)
                if buf[pos] == "}":
                    if not expect_first:
                        return _invalid_if_unchanged(0)  # trailing comma
                    pos += 1
                    break
                entry_status, key, raw_obj, _raw_len = _parse_entry()
                if entry_status != "ok" or key is None or raw_obj is None:
                    return _finish_status(entry_status, 0)
                prev_doc = last_doc_for_key.get(key)
                if prev_doc == doc_idx:
                    return ("duplicate_key", 0)
                if prev_doc is None:
                    key_bytes = len(key.encode("utf-8", errors="surrogatepass"))
                    if (
                        len(last_doc_for_key) >= max_keys
                        or key_index_bytes + key_bytes > max_key_index_bytes
                    ):
                        return ("limit_exceeded", 0)
                    key_index_bytes += key_bytes
                dec_status, _parsed_obj = _decode_strict_object(raw_obj)
                if dec_status != "ok":
                    return _finish_status(dec_status, 0)
                last_doc_for_key[key] = doc_idx

                skip_ws()
                if not ensure(1):
                    return _invalid_if_unchanged(0)
                ch = buf[pos]
                if ch == ",":
                    pos += 1
                    expect_first = False
                    continue
                if ch == "}":
                    pos += 1
                    break
                return _invalid_if_unchanged(0)

            doc_idx += 1
            skip_ws()
            if not ensure(1):
                break
            if buf[pos] != "{":
                return _invalid_if_unchanged(0)

        pass1_doc_count = doc_idx
        if not _stat_unchanged():
            return ("changed", 0)
        if not eof or bytes_read != expected_size:
            return ("unreadable", 0)

        # Pass 2 streams only effective last-wins entries in bounded batches.
        reset_stream()
        skip_ws()
        if not ensure(1) or buf[pos] != "{":
            return ("changed", 0)

        doc_idx = 0
        while True:
            pos += 1
            expect_first = True
            while True:
                skip_ws()
                if not ensure(1):
                    return ("changed", verified)
                if buf[pos] == "}":
                    if not expect_first:
                        return ("changed", verified)
                    pos += 1
                    break
                entry_status, key, raw_obj, raw_len = _parse_entry()
                if entry_status != "ok" or key is None or raw_obj is None:
                    return ("changed", verified)
                if last_doc_for_key.get(key) == doc_idx:
                    last_doc_for_key[key] = -1
                    dec_status, parsed_obj = _decode_strict_object(raw_obj)
                    if dec_status != "ok" or parsed_obj is None:
                        return ("changed", verified)
                    batch.append((key, parsed_obj))
                    batch_bytes += raw_len
                    if len(batch) >= eff_batch_size or batch_bytes >= eff_max_batch_bytes:
                        err = flush_batch()
                        if err is not None:
                            return err

                skip_ws()
                if not ensure(1):
                    return ("changed", verified)
                ch = buf[pos]
                if ch == ",":
                    pos += 1
                    expect_first = False
                    continue
                if ch == "}":
                    pos += 1
                    break
                return ("changed", verified)

            doc_idx += 1
            skip_ws()
            if not ensure(1):
                break
            if buf[pos] != "{":
                return ("changed", verified)

        err = flush_batch()
        if err is not None:
            return err
        if (
            doc_idx != pass1_doc_count
            or verified != len(last_doc_for_key)
            or not _stat_unchanged()
        ):
            return ("changed", verified)
        if not eof or bytes_read != expected_size:
            return ("unreadable", verified)
        return ("verified", verified)
    except _StreamChanged:
        return ("changed", verified)
    except _StreamUnreadable:
        return ("unreadable", verified)
    except UnicodeDecodeError:
        return _invalid_if_unchanged(verified)
    except OSError:
        return ("unreadable", verified)
    finally:
        os.close(fd)


def atomic_temp_path(target: str | Path) -> Path:
    """Deterministic single temp sibling for ``target`` (at most one per target)."""

    target = Path(target)
    return target.with_name(f"{target.name}.tmp")


_KEPT_TEMP_REPORTED: set[tuple[str, int, int]] = set()
_LOG = logging.getLogger(__name__)


def sweep_stale_temp_siblings(
    target: str | Path,
    *,
    keep_newer: bool = False,
    kept: list[Path] | None = None,
    legacy_names: tuple[str, ...] = (),
    reclaim_corrupt_older_than_seconds: float | None = None,
    allow_concatenated_objects: bool = False,
    now_ns: int | None = None,
) -> list[Path]:
    """Remove leftover temp siblings of ``target``; never touch ``target`` itself.

    Matches the deterministic names (``<name>.tmp``, ``.<name>.tmp``) plus the
    legacy random names (``<name>.<32 hex>.tmp``, ``.<name>.<32 hex>.tmp`` and the
    reconciler's ``.<name>.<pid>.<32 hex>.tmp``) written by earlier releases.  Only
    regular files (symlinks are never followed or removed) that are siblings of
    this exact target name match, so other targets and foreign files are safe.

    Callers must hold the store's exclusive write lock so no in-flight write can
    be removed.  With ``keep_newer`` a temp file whose mtime is newer than the
    real file (or any temp when the real file is absent) is kept, appended to
    ``kept`` and reported once with its path and size, because it may hold data
    the real file does not.  When ``reclaim_corrupt_older_than_seconds`` is set,
    every matching temp sibling is gated unconditionally on that age threshold
    and content check regardless of ``target`` mtime ordering: recent temps are
    kept without parsing, and temps older than the threshold are removed only if
    streaming validation proves them invalid/truncated JSON or byte-identical to
    ``target``.
    """

    target = Path(target)
    removed: list[Path] = []
    try:
        entries = list(os.scandir(target.parent))
    except OSError:
        return removed
    name = target.name
    reclaim_by_age_and_content = reclaim_corrupt_older_than_seconds is not None
    target_mtime_ns: int | None = None
    if keep_newer and not reclaim_by_age_and_content:
        try:
            target_mtime_ns = os.stat(target, follow_symlinks=False).st_mtime_ns
        except OSError:
            target_mtime_ns = None
    effective_now_ns = (
        (time.time_ns() if now_ns is None else int(now_ns))
        if reclaim_by_age_and_content
        else None
    )
    min_age_ns = (
        int(float(reclaim_corrupt_older_than_seconds) * 1_000_000_000)
        if reclaim_by_age_and_content
        else None
    )
    for entry in entries:
        if not _is_stale_temp_candidate(name, entry.name, legacy_names):
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if reclaim_by_age_and_content:
            if (
                effective_now_ns is not None
                and min_age_ns is not None
                and (effective_now_ns - info.st_mtime_ns) > min_age_ns
            ):
                reason: str | None = None
                json_status = classify_json_object_file(
                    entry.path,
                    allow_concatenated_objects=allow_concatenated_objects,
                )
                if json_status == "invalid":
                    reason = "corrupt"
                elif json_status == "valid" and files_byte_identical(entry.path, target):
                    reason = "identical"
                if reason is not None:
                    try:
                        current = os.lstat(entry.path)
                        if (
                            stat.S_ISREG(current.st_mode)
                            and current.st_dev == info.st_dev
                            and current.st_ino == info.st_ino
                            and current.st_mtime_ns == info.st_mtime_ns
                            and current.st_size == info.st_size
                        ):
                            os.unlink(entry.path)
                            removed.append(Path(entry.path))
                            _LOG.warning(
                                "removed %s stale temp file for %s: %s (%d bytes)",
                                reason,
                                target,
                                entry.path,
                                info.st_size,
                            )
                            continue
                    except OSError:
                        continue
            path = Path(entry.path)
            if kept is not None:
                kept.append(path)
            key = (entry.path, info.st_mtime_ns, info.st_size)
            if key not in _KEPT_TEMP_REPORTED:
                _KEPT_TEMP_REPORTED.add(key)
                _LOG.warning(
                    "kept temp file for %s: %s (%d bytes)",
                    target,
                    entry.path,
                    info.st_size,
                )
            continue
        if keep_newer and (target_mtime_ns is None or info.st_mtime_ns > target_mtime_ns):
            path = Path(entry.path)
            if kept is not None:
                kept.append(path)
            key = (entry.path, info.st_mtime_ns, info.st_size)
            if key not in _KEPT_TEMP_REPORTED:
                _KEPT_TEMP_REPORTED.add(key)
                _LOG.warning(
                    "kept temp file newer than %s: %s (%d bytes)",
                    target,
                    entry.path,
                    info.st_size,
                )
            continue
        try:
            os.unlink(entry.path)
            removed.append(Path(entry.path))
            _LOG.warning(
                "removed stale temp file for %s: %s (%d bytes)",
                target,
                entry.path,
                info.st_size,
            )
        except OSError:
            continue
    return removed


def sweep_locked_stale_temp_siblings(
    target: str | Path,
    *,
    lock_path: str | Path | None = None,
    keep_newer: bool = True,
    kept: list[Path] | None = None,
    legacy_names: tuple[str, ...] = (),
    nonblocking: bool = False,
    reclaim_corrupt_older_than_seconds: float | None = None,
    allow_concatenated_objects: bool = False,
    now_ns: int | None = None,
) -> list[Path]:
    """Sweep stale temp siblings of ``target`` while holding its exclusive lock.

    Returns immediately without creating or opening ``lock_path`` when no
    matching regular non-symlink temp sibling exists.
    """

    target = Path(target)
    try:
        entries = list(os.scandir(target.parent))
    except OSError:
        return []
    has_candidate = False
    for entry in entries:
        if not _is_stale_temp_candidate(target.name, entry.name, legacy_names):
            continue
        try:
            if entry.is_file(follow_symlinks=False):
                has_candidate = True
                break
        except OSError:
            continue
    if not has_candidate:
        return []
    effective_lock = (
        Path(lock_path)
        if lock_path is not None
        else target.with_name(f".{target.name}.lock")
    )
    open_flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(effective_lock, open_flags, 0o600)
    except OSError:
        return []
    try:
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return []
        except OSError:
            return []
        if fcntl is not None:
            mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            try:
                fcntl.flock(descriptor, mode)
            except OSError:
                return []
        try:
            return sweep_stale_temp_siblings(
                target,
                keep_newer=keep_newer,
                kept=kept,
                legacy_names=legacy_names,
                reclaim_corrupt_older_than_seconds=reclaim_corrupt_older_than_seconds,
                allow_concatenated_objects=allow_concatenated_objects,
                now_ns=now_ns,
            )
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(descriptor)


@contextmanager
def _atomic_write_dir_guard(
    directory: Path,
    *,
    blocking: bool,
) -> Iterator[int | None]:
    """Acquire an advisory flock on ``directory`` for atomic write/cleanup exclusion.

    Separate ``os.open`` calls produce distinct open file descriptions so
    ``fcntl.flock`` serializes both separate processes and separate threads in
    the same process without creating any extra file or inode on disk.
    """
    if not blocking and fcntl is None:
        yield None
        return
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    directory_fd: int | None = None
    locked = False
    try:
        try:
            directory_fd = os.open(directory, open_flags)
        except OSError:
            if blocking:
                raise
            yield None
            return
        if fcntl is not None:
            mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(directory_fd, mode)
                locked = True
            except OSError:
                if blocking:
                    raise
                yield None
                return
        yield directory_fd
    finally:
        if directory_fd is not None:
            if locked and fcntl is not None:
                try:
                    fcntl.flock(directory_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(directory_fd)


@contextmanager
def atomic_write_guard(
    target: str | Path,
    *,
    blocking: bool = False,
) -> Iterator[bool]:
    """Serialize destructive cleanup against ``atomic_write_text`` for ``target``.

    Yields ``True`` when cross-process write exclusion is held for
    ``Path(target).parent``, or ``False`` when unavailable/contended in
    non-blocking mode so callers can fail closed and preserve files.
    """
    with _atomic_write_dir_guard(Path(target).parent, blocking=blocking) as directory_fd:
        yield directory_fd is not None


def atomic_write_text(
    target: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    preserve_existing_temp: Callable[[Path], bool] | None = None,
) -> None:
    """Durably replace ``target`` through one deterministic temp file.

    The temp file is removed on every exit path, so a failed write leaves no
    orphan; a hard kill leaves at most the single deterministic temp, which
    ``sweep_stale_temp_siblings`` removes on the owner's next start.  A
    cross-process directory flock spans opening the temp file through
    ``os.replace`` and ``finally`` cleanup so cooperating cleaners using
    ``atomic_write_guard`` cannot unlink in-flight writes or newly committed
    targets.  When ``preserve_existing_temp`` is supplied, an existing temp
    file is inspected under the same lock: non-regular, preserved, or changed
    files raise ``FileExistsError`` untouched, and only a temp created by this
    call is removed in ``finally``.
    """

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = atomic_temp_path(target)
    with _atomic_write_dir_guard(target.parent, blocking=True) as directory_fd:
        should_cleanup_temp = preserve_existing_temp is None
        try:
            if preserve_existing_temp is None:
                with temporary.open("w", encoding=encoding) as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
            else:
                try:
                    existing_stat: os.stat_result | None = os.lstat(temporary)
                except FileNotFoundError:
                    existing_stat = None
                if existing_stat is not None:
                    if not stat.S_ISREG(existing_stat.st_mode):
                        raise FileExistsError(
                            errno.EEXIST,
                            "preserved non-regular temp file",
                            str(temporary),
                        )
                    if preserve_existing_temp(temporary):
                        raise FileExistsError(
                            errno.EEXIST,
                            "preserved existing temp file",
                            str(temporary),
                        )
                    current_stat = os.lstat(temporary)
                    if not _stat_matches(current_stat, existing_stat):
                        raise FileExistsError(
                            errno.EEXIST,
                            "preserved changed temp file",
                            str(temporary),
                        )
                    os.unlink(temporary)
                fd = os.open(
                    temporary,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    0o666,
                )
                should_cleanup_temp = True
                try:
                    handle = os.fdopen(fd, "w", encoding=encoding)
                except Exception:
                    os.close(fd)
                    raise
                with handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
            os.replace(temporary, target)
            if directory_fd is not None:
                os.fsync(directory_fd)
        finally:
            if should_cleanup_temp:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


class AtomicJsonRecordStore:
    """Concurrent-safe JSON object store with locked atomic replacement."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")
        self._thread_lock = threading.RLock()
        try:
            self.sweep_stale_temp()
        except OSError:
            pass

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[None]:
        with self._thread_lock:
            descriptor = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if fcntl is not None:
                    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                    fcntl.flock(descriptor, mode)
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    def _read_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        text = self.path.read_text(encoding="utf-8")
        if not text.strip():
            return {}
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(f"JSON record store must contain an object: {self.path}")
        return {
            str(record_id): dict(record)
            for record_id, record in payload.items()
            if isinstance(record, Mapping)
        }

    def _write_unlocked(self, payload: Mapping[str, Mapping[str, Any]]) -> None:
        # Compact, key-sorted JSON: still plain JSON, so older readers parse it
        # unchanged, but without the indent=2 whitespace inflation.  The single
        # deterministic temp (removed on every exit path) is swept on start-up.
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        atomic_write_text(self.path, text)

    def sweep_stale_temp(self) -> list[Path]:
        """Remove temp siblings left by a hard-killed writer (lock-guarded)."""

        with self._locked(exclusive=True):
            return sweep_stale_temp_siblings(self.path)

    def compare_and_set_many(
        self,
        updates: list[tuple[str, dict[str, Any] | None, dict[str, Any]]],
    ) -> list[bool]:
        """Apply several snapshot-guarded replacements with one read and one rewrite."""

        for record_id, _expected, _payload in updates:
            if not str(record_id).strip():
                raise ValueError("record_id is required")
        results: list[bool] = []
        with self._locked(exclusive=True):
            records = self._read_unlocked()
            changed = False
            for record_id, expected, payload in updates:
                if records.get(str(record_id)) != expected:
                    results.append(False)
                    continue
                records[str(record_id)] = dict(payload)
                results.append(True)
                changed = True
            if changed:
                self._write_unlocked(records)
        return results

    def put(self, record_id: str, payload: dict[str, Any]) -> None:
        if not str(record_id).strip():
            raise ValueError("record_id is required")
        with self._locked(exclusive=True):
            records = self._read_unlocked()
            records[str(record_id)] = dict(payload)
            self._write_unlocked(records)

    def compare_and_set(
        self,
        record_id: str,
        expected_payload: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically replace one record if its complete snapshot still matches."""

        if not str(record_id).strip():
            raise ValueError("record_id is required")
        with self._locked(exclusive=True):
            records = self._read_unlocked()
            current = records.get(str(record_id))
            if current != expected_payload:
                return False, dict(current) if current is not None else None
            records[str(record_id)] = dict(payload)
            self._write_unlocked(records)
            return True, dict(payload)

    def delete_if_matches(self, record_id: str, expected_payload: dict[str, Any]) -> bool:
        """Delete one record if no concurrent writer changed it."""

        if not str(record_id).strip():
            raise ValueError("record_id is required")
        with self._locked(exclusive=True):
            records = self._read_unlocked()
            if records.get(str(record_id)) != expected_payload:
                return False
            del records[str(record_id)]
            self._write_unlocked(records)
            return True

    def insert_if_absent(
        self,
        record_id: str,
        payload: dict[str, Any],
        *,
        unique_fields: tuple[str, ...] = (),
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically insert or return the canonical colliding payload."""

        if not str(record_id).strip():
            raise ValueError("record_id is required")
        fields = tuple(str(field).strip() for field in unique_fields)
        if any(not field for field in fields):
            raise ValueError("unique_fields must contain non-empty field names")
        missing = [field for field in fields if field not in payload]
        if missing:
            raise ValueError(f"payload missing unique fields: {missing}")

        with self._locked(exclusive=True):
            records = self._read_unlocked()
            existing = records.get(str(record_id))
            if existing is not None:
                return False, dict(existing)
            if fields:
                for candidate in records.values():
                    if all(candidate.get(field) == payload.get(field) for field in fields):
                        return False, dict(candidate)
            records[str(record_id)] = dict(payload)
            self._write_unlocked(records)
        return True, dict(payload)

    def get(self, record_id: str) -> dict[str, Any] | None:
        with self._locked(exclusive=False):
            record = self._read_unlocked().get(str(record_id))
        return dict(record) if record is not None else None

    def list_all(self) -> list[dict[str, Any]]:
        with self._locked(exclusive=False):
            records = self._read_unlocked()
        return [dict(records[key]) for key in sorted(records)]


def build_record_store(
    *,
    backend: str,
    dsn: str | None,
    table_name: str,
    json_path: str | Path,
    owner_service: str,
) -> AtomicJsonRecordStore | PostgresJsonOwnerStore:
    normalized = str(backend or "json").strip().lower() or "json"
    if normalized == "json":
        return AtomicJsonRecordStore(json_path)
    if normalized != "postgres":
        raise ValueError("delivery store backend must be json or postgres")
    if not dsn:
        raise ValueError("DSN required for postgres delivery store")
    store = PostgresJsonOwnerStore(
        dsn=dsn,
        table=table_name,
        owner_service=owner_service,
        bootstrap=True,
    )
    if json_path:
        try:
            sweep_locked_stale_temp_siblings(json_path, keep_newer=True)
        except OSError:
            pass
    return store


@dataclass(frozen=True)
class ReliableOutboxRecord:
    record: OutboxRecord
    delivery_ready: bool = True
    next_attempt_at: datetime | None = None
    redrive_count: int = 0
    last_redrive_actor: str | None = None
    last_redrive_note: str | None = None
    transition: Mapping[str, Any] | None = None
    claim_token: str | None = None
    claim_expires_at: datetime | None = None

    @property
    def outbox_id(self) -> str:
        return self.record.outbox_id

    @property
    def owner_service(self) -> str:
        return self.record.owner_service

    @property
    def event(self) -> EventEnvelope:
        return self.record.event

    @property
    def status(self) -> OutboxRecordStatus:
        return self.record.status  # type: ignore[return-value]

    @property
    def delivery_attempts(self) -> int:
        return self.record.delivery_attempts

    @property
    def last_error(self) -> str | None:
        return self.record.last_error

    def to_dict(self) -> dict[str, Any]:
        payload = self.record.to_dict()
        payload["delivery"] = {
            "ready": self.delivery_ready,
            "next_attempt_at": _format_time(self.next_attempt_at),
            "redrive_count": self.redrive_count,
            "last_redrive_actor": self.last_redrive_actor,
            "last_redrive_note": self.last_redrive_note,
            "transition": dict(self.transition or {}),
            "claim_token": self.claim_token,
            "claim_expires_at": _format_time(self.claim_expires_at),
        }
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReliableOutboxRecord":
        delivery = payload.get("delivery")
        delivery = dict(delivery) if isinstance(delivery, Mapping) else {}
        return cls(
            record=OutboxRecord.from_dict(payload),
            delivery_ready=bool(delivery.get("ready", True)),
            next_attempt_at=_parse_time(delivery.get("next_attempt_at")),
            redrive_count=int(delivery.get("redrive_count", 0)),
            last_redrive_actor=delivery.get("last_redrive_actor"),
            last_redrive_note=delivery.get("last_redrive_note"),
            transition=dict(delivery.get("transition") or {}),
            claim_token=delivery.get("claim_token"),
            claim_expires_at=_parse_time(delivery.get("claim_expires_at")),
        )

    def activate(self) -> "ReliableOutboxRecord":
        if (
            self.delivery_ready
            or self.status != OutboxRecordStatus.PENDING
            or self.claim_token is not None
        ):
            raise ValueError(f"only an unclaimed prepared outbox record can activate: {self.outbox_id}")
        return ReliableOutboxRecord(
            record=_copy_outbox(self.record, updated_at=utc_now()),
            delivery_ready=True,
            redrive_count=self.redrive_count,
            last_redrive_actor=self.last_redrive_actor,
            last_redrive_note=self.last_redrive_note,
            transition=self.transition,
        )

    def claim_for_delivery(
        self,
        *,
        token: str,
        lease_seconds: float,
        now: datetime | None = None,
    ) -> "ReliableOutboxRecord":
        effective_now = now or utc_now()
        if not str(token).strip():
            raise ValueError("delivery claim token is required")
        if not self.is_due(effective_now):
            raise ValueError(f"outbox record is not due: {self.outbox_id}")
        return ReliableOutboxRecord(
            record=_copy_outbox(self.record, updated_at=effective_now),
            delivery_ready=self.delivery_ready,
            next_attempt_at=self.next_attempt_at,
            redrive_count=self.redrive_count,
            last_redrive_actor=self.last_redrive_actor,
            last_redrive_note=self.last_redrive_note,
            transition=self.transition,
            claim_token=str(token).strip(),
            claim_expires_at=effective_now
            + timedelta(seconds=max(1.0, float(lease_seconds))),
        )

    def mark_published(self) -> "ReliableOutboxRecord":
        return ReliableOutboxRecord(
            record=self.record.mark_published(),
            delivery_ready=False,
            redrive_count=self.redrive_count,
            last_redrive_actor=self.last_redrive_actor,
            last_redrive_note=self.last_redrive_note,
            transition=self.transition,
        )

    def mark_failed(
        self,
        error: str,
        *,
        max_attempts: int,
        base_delay_seconds: float,
        now: datetime | None = None,
        permanent: bool = False,
    ) -> "ReliableOutboxRecord":
        attempt = self.delivery_attempts + 1
        dead_lettered = permanent or attempt >= max(1, int(max_attempts))
        failed = self.record.mark_failed(error, dead_lettered=dead_lettered)
        effective_now = now or utc_now()
        delay = max(0.0, float(base_delay_seconds)) * (2 ** max(0, attempt - 1))
        return ReliableOutboxRecord(
            record=failed,
            delivery_ready=not dead_lettered,
            next_attempt_at=None if dead_lettered else effective_now + timedelta(seconds=delay),
            redrive_count=self.redrive_count,
            last_redrive_actor=self.last_redrive_actor,
            last_redrive_note=self.last_redrive_note,
            transition=self.transition,
        )

    def redrive(self, *, actor: str, note: str, now: datetime | None = None) -> "ReliableOutboxRecord":
        if self.status != OutboxRecordStatus.DEAD_LETTERED:
            raise ValueError("only dead-lettered outbox records may be redriven")
        if not str(actor).strip() or not str(note).strip():
            raise ValueError("redrive actor and note are required")
        effective_now = now or utc_now()
        reset = OutboxRecord(
            outbox_id=self.outbox_id,
            owner_service=self.owner_service,
            event=self.event,
            status=OutboxRecordStatus.PENDING,
            created_at=self.record.created_at,
            updated_at=effective_now,
            delivery_attempts=0,
        )
        return ReliableOutboxRecord(
            record=reset,
            delivery_ready=True,
            next_attempt_at=effective_now,
            redrive_count=self.redrive_count + 1,
            last_redrive_actor=str(actor).strip(),
            last_redrive_note=str(note).strip(),
            transition=self.transition,
        )

    def is_due(self, now: datetime | None = None) -> bool:
        effective_now = now or utc_now()
        if not self.delivery_ready:
            return False
        if self.status not in {OutboxRecordStatus.PENDING, OutboxRecordStatus.FAILED}:
            return False
        if self.claim_token:
            if self.claim_expires_at is None or self.claim_expires_at > effective_now:
                return False
        return self.next_attempt_at is None or self.next_attempt_at <= effective_now


def _copy_outbox(record: OutboxRecord, *, updated_at: datetime) -> OutboxRecord:
    return OutboxRecord(
        outbox_id=record.outbox_id,
        owner_service=record.owner_service,
        event=record.event,
        status=record.status,
        created_at=record.created_at,
        updated_at=updated_at,
        delivery_attempts=record.delivery_attempts,
        published_at=record.published_at,
        last_error=record.last_error,
    )


class ReliableOutboxStore:
    """Persistence facade for prepared, retrying, and DLQ outbox records."""

    def __init__(
        self,
        *,
        backend: str,
        dsn: str | None,
        table_name: str,
        json_path: str | Path,
        owner_service: str,
    ) -> None:
        self.impl = build_record_store(
            backend=backend,
            dsn=dsn,
            table_name=table_name,
            json_path=json_path,
            owner_service=owner_service,
        )

    def put(self, record: ReliableOutboxRecord | OutboxRecord) -> None:
        normalized = (
            record
            if isinstance(record, ReliableOutboxRecord)
            else ReliableOutboxRecord(record=record)
        )
        self.impl.put(normalized.outbox_id, normalized.to_dict())

    def get(self, outbox_id: str) -> ReliableOutboxRecord | None:
        payload = self.impl.get(outbox_id)
        return ReliableOutboxRecord.from_dict(payload) if payload is not None else None

    def prepare(
        self,
        *,
        record: OutboxRecord,
        transition: Mapping[str, Any],
    ) -> ReliableOutboxRecord:
        prepared = ReliableOutboxRecord(
            record=record,
            delivery_ready=False,
            transition=dict(transition),
        )
        inserted, canonical_payload = self.impl.insert_if_absent(
            prepared.outbox_id,
            prepared.to_dict(),
        )
        canonical = ReliableOutboxRecord.from_dict(canonical_payload)
        if not inserted:
            _assert_same_prepared_semantics(
                existing=canonical,
                incoming_record=record,
                incoming_transition=transition,
            )
        return canonical

    def activate(self, record: ReliableOutboxRecord) -> ReliableOutboxRecord:
        # ``prepare`` deliberately returns the canonical record on exact
        # retries.  It may already be ready, leased, or terminal; those states
        # are monotonic and must never be rebuilt from ``activate()``, which
        # would otherwise erase a live worker claim.
        if (
            record.delivery_ready
            or record.status != OutboxRecordStatus.PENDING
            or record.claim_token is not None
        ):
            canonical = self.get(record.outbox_id)
            if canonical is None:
                raise ValueError(f"outbox record disappeared: {record.outbox_id}")
            _assert_same_prepared_semantics(
                existing=canonical,
                incoming_record=record.record,
                incoming_transition=record.transition or {},
            )
            if canonical.delivery_ready or canonical.status != OutboxRecordStatus.PENDING:
                return canonical
            raise ValueError(f"outbox activation supplied a stale advanced record: {record.outbox_id}")

        activated = record.activate()
        replaced, canonical_payload = self.impl.compare_and_set(
            record.outbox_id,
            record.to_dict(),
            activated.to_dict(),
        )
        if replaced:
            return activated
        if canonical_payload is None:
            raise ValueError(f"prepared outbox record disappeared: {record.outbox_id}")
        canonical = ReliableOutboxRecord.from_dict(canonical_payload)
        _assert_same_prepared_semantics(
            existing=canonical,
            incoming_record=record.record,
            incoming_transition=record.transition or {},
        )
        if canonical.delivery_ready or canonical.status != OutboxRecordStatus.PENDING:
            return canonical
        raise ValueError(f"prepared outbox activation changed concurrently: {record.outbox_id}")

    def discard_prepared(self, record: ReliableOutboxRecord) -> bool:
        """Remove an inert intent only while its exact prepared snapshot remains."""

        if record.delivery_ready or record.status != OutboxRecordStatus.PENDING:
            raise ValueError("only pending, non-deliverable prepared records may be discarded")
        if record.claim_token:
            raise ValueError("claimed outbox records cannot be discarded")
        return self.impl.delete_if_matches(record.outbox_id, record.to_dict())

    def list_all(self) -> list[ReliableOutboxRecord]:
        return [ReliableOutboxRecord.from_dict(payload) for payload in self.impl.list_all()]

    def _list_matching(
        self, statuses: set[str], *, delivery_ready: bool
    ) -> list[ReliableOutboxRecord]:
        # Filter on the raw payload first so published/dead records (the bulk of
        # a long-lived store) never get an envelope and record built for them.
        matched: list[ReliableOutboxRecord] = []
        for payload in self.impl.list_all():
            delivery = payload.get("delivery")
            ready = bool(delivery.get("ready", True)) if isinstance(delivery, Mapping) else True
            status = payload.get("status", OutboxRecordStatus.PENDING.value)
            status = getattr(status, "value", status)
            if ready != delivery_ready or str(status) not in statuses:
                continue
            matched.append(ReliableOutboxRecord.from_dict(payload))
        return matched

    def list_pending_and_failed(self) -> list[ReliableOutboxRecord]:
        return self._list_matching(
            {OutboxRecordStatus.PENDING.value, OutboxRecordStatus.FAILED.value},
            delivery_ready=True,
        )

    def list_due(self, *, now: datetime | None = None) -> list[ReliableOutboxRecord]:
        return [record for record in self.list_pending_and_failed() if record.is_due(now)]

    def claim_due(
        self,
        *,
        worker_id: str,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
        limit: int | None = None,
    ) -> list[ReliableOutboxRecord]:
        """Atomically lease due records so only one worker completes each attempt."""

        effective_now = now or utc_now()
        claimed: list[ReliableOutboxRecord] = []
        pending: list[tuple[ReliableOutboxRecord, ReliableOutboxRecord]] = []
        max_claims = None if limit is None else max(0, int(limit))
        for candidate in self.list_due(now=effective_now):
            if max_claims is not None and len(pending) >= max_claims:
                break
            token = f"{str(worker_id).strip() or 'worker'}:{uuid.uuid4()}"
            pending.append(
                (
                    candidate,
                    candidate.claim_for_delivery(
                        token=token,
                        lease_seconds=lease_seconds,
                        now=effective_now,
                    ),
                )
            )
        if not pending:
            return claimed
        batch = getattr(self.impl, "compare_and_set_many", None)
        if batch is not None:
            outcomes = batch(
                [(c.outbox_id, c.to_dict(), leased.to_dict()) for c, leased in pending]
            )
        else:
            outcomes = [
                self.impl.compare_and_set(c.outbox_id, c.to_dict(), leased.to_dict())[0]
                for c, leased in pending
            ]
        for (_candidate, leased), replaced in zip(pending, outcomes):
            if replaced:
                claimed.append(leased)
        return claimed

    def complete_published(
        self,
        claimed: ReliableOutboxRecord,
    ) -> tuple[bool, ReliableOutboxRecord]:
        return self._complete_claim(claimed, claimed.mark_published())

    def complete_failed(
        self,
        claimed: ReliableOutboxRecord,
        error: str,
        *,
        max_attempts: int,
        base_delay_seconds: float,
        now: datetime | None = None,
        permanent: bool = False,
    ) -> tuple[bool, ReliableOutboxRecord]:
        failed = claimed.mark_failed(
            error,
            max_attempts=max_attempts,
            base_delay_seconds=base_delay_seconds,
            now=now,
            permanent=permanent,
        )
        return self._complete_claim(claimed, failed)

    def _complete_claim(
        self,
        claimed: ReliableOutboxRecord,
        completed: ReliableOutboxRecord,
    ) -> tuple[bool, ReliableOutboxRecord]:
        if not claimed.claim_token:
            raise ValueError("outbox completion requires a delivery claim")
        replaced, canonical_payload = self.impl.compare_and_set(
            claimed.outbox_id,
            claimed.to_dict(),
            completed.to_dict(),
        )
        if replaced:
            return True, completed
        if canonical_payload is None:
            raise ValueError(f"claimed outbox record disappeared: {claimed.outbox_id}")
        return False, ReliableOutboxRecord.from_dict(canonical_payload)

    def list_prepared(self) -> list[ReliableOutboxRecord]:
        return self._list_matching(
            {OutboxRecordStatus.PENDING.value}, delivery_ready=False
        )

    def redrive(self, outbox_id: str, *, actor: str, note: str) -> ReliableOutboxRecord:
        existing = self.get(outbox_id)
        if existing is None:
            raise KeyError(outbox_id)
        redriven = existing.redrive(actor=actor, note=note)
        replaced, canonical_payload = self.impl.compare_and_set(
            outbox_id,
            existing.to_dict(),
            redriven.to_dict(),
        )
        if replaced:
            return redriven
        if canonical_payload is None:
            raise KeyError(outbox_id)
        raise ValueError(f"outbox record changed concurrently before redrive: {outbox_id}")


_STABLE_EVENT_FIELDS = (
    "event_id",
    "event_type",
    "aggregate_type",
    "aggregate_id",
    "sequence_no",
    "payload",
    "idempotency_key",
    "causal_parent_id",
    "producer_service",
    "schema_ref",
    "schema_version",
)


def _assert_same_prepared_semantics(
    *,
    existing: ReliableOutboxRecord,
    incoming_record: OutboxRecord,
    incoming_transition: Mapping[str, Any],
) -> None:
    """Reject deterministic-id reuse for a different delivery intent.

    Trace context plus event/outbox timestamps are deliberately excluded: an
    internal retry constructs fresh observability metadata and must reuse the
    already-persisted canonical envelope.  Domain payload, routing/schema
    identity, owner, and reconciliation transition are immutable semantics.
    """

    mismatches = [
        f"event.{field}"
        for field in _STABLE_EVENT_FIELDS
        if getattr(existing.event, field) != getattr(incoming_record.event, field)
    ]
    if existing.owner_service != incoming_record.owner_service:
        mismatches.append("owner_service")
    if existing.record.schema_version != incoming_record.schema_version:
        mismatches.append("outbox.schema_version")
    if dict(existing.transition or {}) != dict(incoming_transition):
        mismatches.append("transition")
    if mismatches:
        raise ValueError(
            "outbox identity collision for "
            f"outbox_id={incoming_record.outbox_id!r}: mismatched {mismatches}"
        )


class ReliableInboxConcurrencyError(RuntimeError):
    """A transient inbox reservation race prevented receipt finalization."""


class ReliableInboxStore:
    """Persistent inbox receipts keyed by complete immutable event envelopes."""

    def __init__(
        self,
        *,
        backend: str,
        dsn: str | None,
        table_name: str,
        json_path: str | Path,
        owner_service: str,
        consumer_name: str,
    ) -> None:
        self.consumer_name = consumer_name
        self.impl = build_record_store(
            backend=backend,
            dsn=dsn,
            table_name=table_name,
            json_path=json_path,
            owner_service=owner_service,
        )

    def classify(self, event: EventEnvelope) -> tuple[str, dict[str, Any] | None]:
        checksum = sha256_checksum(event.to_dict())
        direct = self.impl.get(event.event_id)
        if direct is not None:
            return ("duplicate", direct) if direct.get("event_checksum") == checksum else ("conflict", direct)
        for existing in self.impl.list_all():
            if existing.get("idempotency_key") != event.idempotency_key:
                continue
            return (
                ("duplicate", existing)
                if existing.get("event_checksum") == checksum
                else ("conflict", existing)
            )
        return "new", None

    def reserve(
        self,
        event: EventEnvelope,
        *,
        result_ref: str,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Atomically claim first-hop admission for an event identity.

        The reservation is written before domain mutation.  Exact concurrent
        callers observe the same reservation instead of both executing the
        consumer, while a divergent event ID or idempotency-key reuse fails
        closed.
        """

        effective_now = now or utc_now()
        payload = {
            "event_id": event.event_id,
            "idempotency_key": event.idempotency_key,
            "event_checksum": sha256_checksum(event.to_dict()),
            "event": event.to_dict(),
            "state": "reserved",
            "result_ref": str(result_ref),
            "reservation_token": str(uuid.uuid4()),
            "reserved_at": _format_time(effective_now),
            "reservation_expires_at": _format_time(
                effective_now + timedelta(seconds=max(1.0, float(lease_seconds)))
            ),
        }
        inserted, canonical = self.impl.insert_if_absent(
            event.event_id,
            payload,
            unique_fields=("idempotency_key",),
        )
        if canonical.get("event_checksum") != payload["event_checksum"]:
            return "conflict", canonical
        if inserted:
            return "claimed", canonical

        if canonical.get("state") == "applied" or isinstance(canonical.get("receipt"), Mapping):
            return "applied", canonical

        if canonical.get("state") != "reserved":
            return "conflict", canonical

        # A reserved result reference is provisional: a legacy/manual
        # Postmortem can become the incident's canonical result while the
        # claimant is running.  Event identity stays immutable and the first
        # applied receipt finalizes the actual result reference.
        expires_at = _parse_time(canonical.get("reservation_expires_at"))
        if expires_at is None or expires_at <= effective_now:
            canonical_id = str(canonical.get("event_id") or event.event_id)
            replaced, durable = self.impl.compare_and_set(
                canonical_id,
                canonical,
                payload,
            )
            if replaced:
                return "claimed", payload
            if durable is None:
                return "in_progress", canonical
            if durable.get("event_checksum") != payload["event_checksum"]:
                return "conflict", durable
            if durable.get("state") == "applied" or isinstance(durable.get("receipt"), Mapping):
                return "applied", durable
            return "in_progress", durable
        return "in_progress", canonical

    def release_reservation(
        self,
        event: EventEnvelope,
        reservation: Mapping[str, Any],
    ) -> bool:
        """Release only the exact still-unapplied reservation after failure."""

        canonical = dict(reservation)
        if canonical.get("state") != "reserved" or canonical.get("receipt") is not None:
            return False
        if canonical.get("event_checksum") != sha256_checksum(event.to_dict()):
            return False
        return self.impl.delete_if_matches(
            str(canonical.get("event_id") or event.event_id),
            canonical,
        )

    def record_applied(
        self,
        event: EventEnvelope,
        *,
        result_ref: str,
        notes: str | None = None,
        reservation: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt = InboxReceipt.record(
            consumer_name=self.consumer_name,
            event=event,
            status=InboxReceiptStatus.APPLIED,
            audit_action_ref=result_ref,
            notes=notes,
        )
        payload = {
            "event_id": event.event_id,
            "idempotency_key": event.idempotency_key,
            "event_checksum": sha256_checksum(event.to_dict()),
            "event": event.to_dict(),
            "receipt": receipt.to_dict(),
            "result_ref": result_ref,
            "state": "applied",
        }

        if reservation is not None:
            claimed = dict(reservation)
            if (
                claimed.get("state") != "reserved"
                or not str(claimed.get("reservation_token") or "").strip()
                or claimed.get("event_checksum") != payload["event_checksum"]
            ):
                raise ReliableInboxConcurrencyError(
                    f"invalid inbox reservation claim for event_id={event.event_id!r}"
                )
            canonical_id = str(claimed.get("event_id") or event.event_id)
            replaced, durable = self.impl.compare_and_set(
                canonical_id,
                claimed,
                payload,
            )
            if replaced:
                return payload
            return self._resolve_applied_cas_loss(
                event=event,
                result_ref=result_ref,
                payload=payload,
                durable=durable,
            )

        inserted, canonical = self.impl.insert_if_absent(
            event.event_id,
            payload,
            unique_fields=("idempotency_key",),
        )
        if inserted:
            return canonical
        if canonical.get("event_checksum") != payload["event_checksum"]:
            raise ValueError(f"divergent replay for event_id={event.event_id!r}")
        if canonical.get("state") == "applied" or isinstance(canonical.get("receipt"), Mapping):
            if str(canonical.get("result_ref") or "") != str(result_ref):
                raise ValueError(f"divergent result for event_id={event.event_id!r}")
            return canonical

        # Reserved receipts must be completed with the exact claim returned by
        # ``reserve``.  An ownerless caller must not adopt a newer claimant's
        # token after lease expiry.
        raise ReliableInboxConcurrencyError(
            f"inbox reservation claim required for event_id={event.event_id!r}"
        )

    @staticmethod
    def _resolve_applied_cas_loss(
        *,
        event: EventEnvelope,
        result_ref: str,
        payload: Mapping[str, Any],
        durable: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if durable is None:
            raise ReliableInboxConcurrencyError(
                f"inbox reservation disappeared concurrently for event_id={event.event_id!r}"
            )
        if durable.get("event_checksum") != payload["event_checksum"]:
            raise ValueError(f"divergent replay for event_id={event.event_id!r}")
        if durable.get("state") == "applied" or isinstance(durable.get("receipt"), Mapping):
            if str(durable.get("result_ref") or "") != str(result_ref):
                raise ValueError(f"divergent result for event_id={event.event_id!r}")
            return durable
        raise ReliableInboxConcurrencyError(
            f"inbox reservation changed concurrently for event_id={event.event_id!r}"
        )


def reconcile_prepared(
    store: ReliableOutboxStore,
    *,
    transition_applied: Callable[[Mapping[str, Any]], bool],
) -> int:
    """Activate durable prepared records whose local transition is visible."""

    activated = 0
    for record in store.list_prepared():
        if transition_applied(record.transition or {}):
            store.activate(record)
            activated += 1
    return activated
