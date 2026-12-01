"""Request-scoped stdlib HTTP/HTTPS deadline transport.

Shared by the gateway adapter and Persona daily turns. Callers own body
consumption, streaming, error classification and terminal-success policy.
"""
from __future__ import annotations

import http.client
import socket
import ssl
import time
import urllib.request
from typing import Any, Optional


class _DeadlineBoundedSocket(socket.socket):
    """A `socket.socket` subclass whose `recv`/`recv_into` re-check an
    absolute deadline and shrink the effective per-call timeout to the
    remaining budget before every blocking read.

    A single static `timeout=` on `urlopen()` only bounds each individual
    recv; a "slow drip" sender that keeps returning a few bytes just under
    that per-call timeout, repeatedly, never trips it, and can hold the
    connection open far past the caller's actual total budget -- both
    while blocked parsing response headers (before `urlopen()` ever
    returns control) and while reading an `HTTPError` body via `.read()`.
    Re-homing the connection's socket onto this subclass right after
    connect() makes every subsequent recv shrink its own timeout to
    whatever is left of the deadline, so the total time spent blocked in
    header parsing or body reads (success or error) is bounded by the same
    absolute deadline the SSE line-reading loop already uses.
    """

    _pantheon_deadline: float = float("inf")

    def _pantheon_check_deadline(self) -> None:
        remaining = self._pantheon_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("bounded deadline exceeded while reading the response")
        self.settimeout(remaining)

    def recv(self, *args: Any, **kwargs: Any) -> bytes:
        self._pantheon_check_deadline()
        return super().recv(*args, **kwargs)

    def recv_into(self, *args: Any, **kwargs: Any) -> int:
        self._pantheon_check_deadline()
        return super().recv_into(*args, **kwargs)


def _rebind_socket_to_deadline(sock: socket.socket, deadline: float) -> "_DeadlineBoundedSocket":
    """Re-home an already-connected plain socket onto `_DeadlineBoundedSocket`
    (same underlying fd) so its subsequent recv calls enforce `deadline`.
    """
    original_timeout = sock.gettimeout()
    fd = sock.detach()
    bounded = _DeadlineBoundedSocket(sock.family, sock.type, sock.proto, fileno=fd)
    bounded._pantheon_deadline = deadline
    bounded.settimeout(original_timeout)
    return bounded


class _DeadlineBoundedHTTPConnection(http.client.HTTPConnection):
    """Plain-HTTP connection whose socket is deadline-bound after connect()
    so header parsing and body reads all share one absolute deadline with
    connection establishment, instead of each only being bounded by its own
    static per-call `timeout=`.
    """

    _pantheon_deadline: float = float("inf")

    def connect(self) -> None:
        super().connect()
        self.sock = _rebind_socket_to_deadline(self.sock, self._pantheon_deadline)


class _DeadlineBoundedSSLSocket(ssl.SSLSocket):
    """`ssl.SSLSocket` subclass whose `recv`/`recv_into` enforce the same
    absolute deadline as `_DeadlineBoundedSocket`.

    `ssl.SSLSocket.recv`/`recv_into` are plain Python methods (they call
    into the C-level `_ssl` module themselves, but the methods a caller
    actually invokes are overridable Python methods on this class), so
    installing this subclass as `SSLContext.sslsocket_class` before
    `wrap_socket()` — rather than trying to patch the post-handshake
    instance in place — is enough to bound every post-handshake read the
    same way the plain-HTTP path already bounds its reads.
    """

    _pantheon_deadline: float = float("inf")

    def _pantheon_check_deadline(self) -> None:
        remaining = self._pantheon_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("bounded deadline exceeded while reading the response")
        self.settimeout(remaining)

    def recv(self, *args: Any, **kwargs: Any) -> bytes:
        self._pantheon_check_deadline()
        return super().recv(*args, **kwargs)

    def recv_into(self, *args: Any, **kwargs: Any) -> int:
        self._pantheon_check_deadline()
        return super().recv_into(*args, **kwargs)


class _DeadlineBoundedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection whose socket is deadline-bound end-to-end.

    The pre-TLS TCP socket is deadline-bound the same way the plain-HTTP
    path is. The post-handshake socket is deadline-bound too: `wrap_socket()`
    is asked to produce a `_DeadlineBoundedSSLSocket` instance (via
    `SSLContext.sslsocket_class`, the documented extension point for this
    since Python 3.7) instead of the default `ssl.SSLSocket`, so header
    parsing and body reads over TLS share the same absolute deadline as
    connection establishment -- closing the "slow drip past the static
    per-read timeout" gap this class used to leave open on the HTTPS path.
    """

    _pantheon_deadline: float = float("inf")

    def connect(self) -> None:
        raw = socket.create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        self.sock = _rebind_socket_to_deadline(raw, self._pantheon_deadline)
        if getattr(self, "_tunnel_host", None):
            self._tunnel()
        context = self._context or ssl.create_default_context()
        # Setting this to the same class on every call is idempotent even if
        # `context` is a shared/reused `SSLContext` across concurrent calls;
        # the actual per-call deadline is set on the returned instance below,
        # never on the class or the context, so it cannot leak between calls.
        context.sslsocket_class = _DeadlineBoundedSSLSocket
        wrapped = context.wrap_socket(self.sock, server_hostname=self.host)
        wrapped._pantheon_deadline = self._pantheon_deadline
        self.sock = wrapped


def _deadline_bound_http_connection_factory(deadline: float):
    """Build a per-call factory that produces a fresh, instance-scoped
    `_DeadlineBoundedHTTPConnection` — the deadline lives on the returned
    instance, never on the shared class, so it cannot leak to any other
    call.
    """

    def factory(host: str, **kwargs: Any) -> _DeadlineBoundedHTTPConnection:
        conn = _DeadlineBoundedHTTPConnection(host, **kwargs)
        conn._pantheon_deadline = deadline
        return conn

    return factory


def _deadline_bound_https_connection_factory(deadline: float):
    def factory(host: str, **kwargs: Any) -> _DeadlineBoundedHTTPSConnection:
        conn = _DeadlineBoundedHTTPSConnection(host, **kwargs)
        conn._pantheon_deadline = deadline
        return conn

    return factory


class _DeadlineBoundedHTTPHandler(urllib.request.HTTPHandler):
    """Per-request HTTP handler that builds a fresh deadline-bound
    connection for each call instead of mutating the process-global
    `http.client.HTTPConnection` class.

    The previous implementation temporarily replaced
    `http.client.HTTPConnection`/`HTTPSConnection` for the duration of one
    `urlopen()` call. That mutated shared process-global state: two
    overlapping calls A and B interleaving as A.enter, B.enter, A.exit,
    B.exit meant A.exit restored the pre-A classes (silently discarding
    B's still-active deadline override for any connection B opens after
    that point), and B.exit then restored *A's* classes permanently (since
    that is what B's `__enter__` had captured as "original"), leaving every
    later, wholly unrelated request bound by A's already-expired deadline.
    Building a private `OpenerDirector` per call (see
    `_urlopen_with_deadline` below) means each call's deadline lives only
    on the connection instances it creates -- there is no shared class to
    race over, so overlapping calls (and any request made after either one
    finishes) cannot observe another call's deadline at all.
    """

    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._factory = _deadline_bound_http_connection_factory(deadline)

    def http_open(self, req: "urllib.request.Request") -> Any:
        return self.do_open(self._factory, req)


class _DeadlineBoundedHTTPSHandler(urllib.request.HTTPSHandler):
    """SIMPLIFY-OPENCLAW-001 reviewer defect (fifth corrective pass): this
    previously passed `check_hostname=self._check_hostname` to `do_open()`,
    which forwards its `**http_conn_args` straight to the connection class
    constructor. `HTTPSHandler` never sets a `self._check_hostname`
    attribute (that only exists on the base `urllib.request.HTTPSHandler` in
    some stdlib versions as a local `__init__` variable, never as an
    instance attribute) and `http.client.HTTPSConnection.__init__` does not
    accept a `check_hostname` keyword at all — every real HTTPS request hit
    an unconditional `AttributeError` before ever reaching the network,
    which the caller's broad exception handling then misreported as
    `OPENCLAW_RESPONSES_UNREACHABLE` instead of surfacing the real defect.
    Hostname verification is controlled entirely through `self._context`
    (an `ssl.SSLContext`'s own `check_hostname`/`verify_mode`), which is
    already passed through below.
    """

    def __init__(self, deadline: float, context: Optional[ssl.SSLContext] = None) -> None:
        super().__init__(context=context)
        self._factory = _deadline_bound_https_connection_factory(deadline)

    def https_open(self, req: "urllib.request.Request") -> Any:
        return self.do_open(
            self._factory,
            req,
            context=self._context,
        )


def _urlopen_with_deadline(req: "urllib.request.Request", *, timeout: float, deadline: float) -> Any:
    """Equivalent to `urllib.request.urlopen(req, timeout=timeout)`, but
    connection establishment, header parsing, and any error-body read are
    all bound by the same absolute `deadline` via a request-scoped opener
    -- no process-global `http.client` state is mutated.
    """
    opener = urllib.request.build_opener(
        _DeadlineBoundedHTTPHandler(deadline),
        _DeadlineBoundedHTTPSHandler(deadline),
    )
    return opener.open(req, timeout=timeout)

