"""SSRF-safe public fetch and bounded egress for extractors.

fetch_public() resolves destinations itself, refuses any non-public address
(including IPv6-mapped/6to4/Teredo embeddings), pins the validated address at
connect time so DNS rebinding cannot switch it, re-validates every redirect
hop, and bounds DNS, decompression, total bytes, and wall time.

Extractor traffic (gallery-dl, yt-dlp, including curl_cffi impersonation,
which bypasses Python's resolver) is forced through extractor_egress(): a
loopback-only CONNECT proxy that applies the identical public-destination
policy per tunnel and pins the upstream IP. Extractors receive it as a fixed
--proxy argument; no ambient config, cookies, or env proxies are honored.

The admin-configured LLM endpoint (clipshelf.interpretation) is a separate
trust path: open_trusted() reuses the deadline transport without the
public-destination policy, and refuses every redirect before a body read.
"""
import contextlib
import encodings.idna
import functools
import http.client
import io
import ipaddress
import os
import select
import socket
import socketserver
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

__all__ = ["NetworkError", "Refused", "TooLarge", "fetch_public",
           "open_trusted", "resolve_public", "RedirectRefused",
           "extractor_egress", "extractor_env"]

MAX_REDIRECTS = 10
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
DEFAULT_MAX_BYTES = 8 << 20      # decompressed body ceiling for fetch_public
DEFAULT_TIMEOUT = 30             # whole-fetch wall clock, seconds
HDR_CAP = 64 << 10
TUNNEL_CAP = 4 << 30             # coarse whole-tunnel byte cap (ponytail: TLS
                                 # overhead counts; tighten per-URL if needed)
TUNNEL_TIMEOUT = 1800
TUNNEL_SLOTS = 16                # concurrent extractor connections

UA_BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
UA_FACEBOOK = "facebookexternalhit/1.1"   # shortlink resolvers per tiktok research

_TLS = {"https": ssl.create_default_context()}
_SLOTS = threading.BoundedSemaphore(TUNNEL_SLOTS)


class NetworkError(Exception):
    """Refused or failed public fetch; message is safe to surface."""


class Refused(NetworkError):
    """Deterministic policy refusal (SSRF guard): never transient."""


class TooLarge(NetworkError):
    """The response exceeded the caller's byte bound."""


# ---------------------------------------------------------------- validation

def _assert_public_ip(text):
    """Refuse loopback/private/link-local/reserved/multicast/embedded addresses."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        raise Refused(f"malformed address refused: {text[:64]!r}")
    check = ip
    if isinstance(ip, ipaddress.IPv6Address):
        # belt over 3.13's patched is_global: unwrap embedded IPv4 explicitly
        # (mapped, 6to4, and the NAT64 well-known prefix 64:ff9b::/96; none of
        # them is refused by is_global alone when the payload address is
        # loopback/private)
        emb = ip.ipv4_mapped or ip.sixtofour
        if emb is None and ip in _NAT64:
            emb = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if emb is not None:
            check = emb
    if not ip.is_global or not check.is_global:
        raise Refused(f"non-public destination refused: {text[:64]}")


def _resolve_threaded(getaddr, deadline):
    """One getaddrinfo call in a daemon thread, bounded by deadline.

    getaddrinfo has no timeout parameter, so the lookup runs in a daemon
    thread and an overrunning lookup is abandoned when the budget is spent.
    deadline is a time.monotonic() instant. Returns the getaddrinfo result;
    raises TimeoutError when the budget is spent, passes other errors through.
    Shared by resolve_public and the trusted-endpoint transport.
    """
    box = []

    def _lookup():
        try:
            box.append(getaddr())
        except BaseException as exc:    # re-raised on the waiting thread
            box.append(exc)

    worker = threading.Thread(target=_lookup, daemon=True)
    worker.start()
    worker.join(max(deadline - time.monotonic(), 0.0))
    if not box:                 # lookup still running: budget spent
        raise TimeoutError("deadline exceeded")
    if isinstance(box[0], BaseException):
        raise box[0]
    return box[0]


def resolve_public(host, port, deadline=None):
    """All SOCK_STREAM addresses for host; every one must be globally routable.

    Mixed public+private records fail closed, so a rebinding resolver can never
    sneak a private address past the pin. deadline (a time.monotonic() instant,
    from fetch_public) also bounds the resolver wait: getaddrinfo has no timeout
    parameter, so it runs in a daemon thread and an overrunning lookup is
    abandoned when the whole-fetch budget is spent.
    """
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise NetworkError("fetch exceeded time bound")
    mapped = _map_idna_host(host)
    try:
        if deadline is None:
            infos = socket.getaddrinfo(mapped, port, 0, socket.SOCK_STREAM)
        else:
            infos = _resolve_threaded(
                functools.partial(socket.getaddrinfo, mapped, port, 0,
                                  socket.SOCK_STREAM), deadline)
    except socket.gaierror as exc:
        raise NetworkError(f"cannot resolve {host[:255]!r}: {exc}")
    except TimeoutError as exc:
        raise NetworkError("fetch exceeded time bound") from exc
    out = []
    for family, _type, _proto, _canon, sockaddr in infos:
        _assert_public_ip(sockaddr[0])
        if (family, sockaddr) not in out:
            out.append((family, sockaddr))
    if not out:
        raise NetworkError(f"no usable addresses for {host[:255]!r}")
    return out


def _raw_host(netloc):
    """Hostname from netloc, case preserved: urlsplit().hostname lowercases
    with Python's final-sigma rule (word-final Σ becomes ς), which changes
    the host before the mapping below can check it."""
    host = netloc.rpartition("@")[2]
    if host.startswith("["):
        return host[1:host.find("]")] or host
    return host.partition(":")[0]


def _map_idna_host(raw):
    """Case-map a host and refuse a lossy IDNA 2003 mapping; returns the
    mapped (still-Unicode) host.

    Per-character lower avoids Python's final-sigma rule (Σ must map to σ,
    never ς). The IDNA 2003 codec (the same nameprep encode("idna") applies)
    then maps some characters away that nontransitional processing keeps
    valid and distinct — deletions such as U+1806 or ZWNJ/ZWJ, folds such
    as ς→σ, expansions such as ß→ss — and encoding one would silently fetch
    a different host than the URL names. A label whose nameprep output is
    not its plain NFKC form (the only change case folding and NFKC should
    contribute here) is refused instead."""
    mapped = "".join(ch.lower() for ch in raw)
    for label in mapped.split("."):
        if encodings.idna.nameprep(label) != unicodedata.normalize("NFKC", label):
            raise Refused(f"host {raw[:255]!r} contains a character the IDNA "
                          "2003 codec maps away; refusing it rather than "
                          "fetch a different host")
    return mapped


def validate_url(url, deadline=None):
    """Scheme/host/port/credential checks + validated pinned addresses.

    Returns (scheme, host, port, request_path, [(family, sockaddr), ...]).
    Raises NetworkError on any refusal. deadline bounds the resolver wait.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise NetworkError(f"malformed URL: {exc}")
    if parts.scheme not in ("http", "https"):
        raise NetworkError(f"unsupported scheme {parts.scheme!r}")
    if parts.username or parts.password:
        raise Refused("URL credentials refused")
    host = _raw_host(parts.netloc)
    if not host:
        raise NetworkError("URL has no host")
    try:
        # http.client sends header bytes as latin-1/ascii: send punycode, and
        # refuse labels the IDNA codec rejects (empty or over 63 bytes) here,
        # so neither resolve_public nor the Host header leaks UnicodeError.
        # _map_idna_host first refuses a lossy IDNA 2003 mapping; what it
        # returns is what the URL names, so the encoding stays faithful.
        host = _map_idna_host(host).encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise NetworkError(f"bad host {host[:255]!r}: {exc}")
    default = 443 if parts.scheme == "https" else 80
    if port is None:
        port = default
    elif port != default:
        raise Refused(f"non-standard port {port} refused")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    # http.client sends the request line as ascii; raw non-ASCII would raise
    # UnicodeEncodeError. %-encode as UTF-8; % stays safe so existing
    # escapes survive a redirect hop without double encoding.
    path = urllib.parse.quote(path, safe="/?&=%:@!$'()*+,;~[]")
    return parts.scheme, host, port, path, resolve_public(host, port, deadline)


# ------------------------------------------------------------- pinned fetch

class _DeadlineIO(io.RawIOBase):
    """Response stream that re-tightens the socket timeout to the remaining
    whole-fetch budget before every single read: status line, headers, body.
    A per-recv timeout alone lets a byte-at-a-time trickle reset it forever."""

    def __init__(self, sock, fp, deadline):
        self._sock, self._fp, self._deadline = sock, fp, deadline

    def readable(self):
        return True

    def readinto(self, b):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("fetch exceeded time bound")
        self._sock.settimeout(left)
        return self._fp.readinto1(b)    # at most one recv per call

    def close(self):
        super().close()
        self._fp.close()                # drops the makefile ref on the socket


class _PinnedHTTP(http.client.HTTPConnection):
    """HTTPConnection that connects to one pre-validated sockaddr, never DNS."""

    def __init__(self, host, port, family, sockaddr, deadline, tls_ctx):
        super().__init__(host, port, timeout=deadline - time.monotonic())
        self._family, self._sockaddr, self._tls_ctx = family, sockaddr, tls_ctx
        self._deadline = deadline

    def _left(self):
        """Remaining whole-fetch budget; a spent budget refuses to proceed."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("fetch exceeded time bound")
        return left

    def connect(self):
        self.sock = socket.socket(self._family, socket.SOCK_STREAM)
        self.sock.settimeout(self._left())
        self.sock.connect(self._sockaddr)
        if self._tls_ctx is not None:
            # CPython bounds the whole TLS handshake by the socket timeout.
            self.sock.settimeout(self._left())
            self.sock = self._tls_ctx.wrap_socket(self.sock, server_hostname=self.host)

    def response_class(self, sock, **kwargs):
        """HTTPResponse whose every read is bounded by the whole-fetch deadline."""
        resp = http.client.HTTPResponse(sock, **kwargs)
        resp.fp = io.BufferedReader(_DeadlineIO(sock, resp.fp, self._deadline))
        return resp


def _open_pinned(scheme, host, port, path, infos, user_agent, deadline):
    headers = {"Host": host if port in (80, 443) else f"{host}:{port}",
               "User-Agent": user_agent, "Accept": "*/*",
               "Accept-Encoding": "gzip, deflate", "Connection": "close"}
    last = None
    for family, sockaddr in infos:
        if deadline - time.monotonic() <= 0.05:
            raise NetworkError("fetch exceeded time bound")
        conn = _PinnedHTTP(host, port, family, sockaddr, deadline, _TLS.get(scheme))
        try:
            conn.request("GET", path, headers=headers)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            last = exc
            conn.close()
            if deadline - time.monotonic() <= 0.05:
                raise NetworkError("fetch exceeded time bound") from exc
    raise NetworkError(f"connect to {host[:255]} failed: {last}")


def _bounded_read(resp, encoding, max_bytes, deadline):
    """Decompression-bounded read; gzip/deflate bombs die at max_bytes.

    Reads one raw chunk at a time; resp's _DeadlineIO stream bounds every
    socket read by the whole-fetch deadline, so a slow trickle can never
    stretch the fetch past it. The loop stops at the end of the compressed
    member: bytes past it are a framing violation and raise NetworkError,
    so a trailer can never accumulate in unused_data past one chunk or
    outlast the deadline (CLIP-139).
    """
    enc = (encoding or "").strip().lower()
    dec = None
    if enc in ("gzip", "x-gzip"):
        dec = zlib.decompressobj(47)          # auto zlib/gzip header
    elif enc in ("deflate", "zlib"):
        dec = zlib.decompressobj(47)
    out = bytearray()

    def room():
        return max_bytes - len(out)

    def absorb(piece):
        out.extend(piece)
        if len(out) > max_bytes:
            raise TooLarge(f"response exceeds {max_bytes} byte bound")

    def raw_read(size):
        try:
            return resp.read1(size)
        except TimeoutError as exc:   # deadline-tightened timeout ran out
            raise NetworkError("fetch exceeded time bound") from exc
        except OSError as exc:
            raise NetworkError(f"connection lost mid-body: {exc}") from exc

    try:
        while True:
            if dec is not None and dec.eof:
                # Member complete: any later byte is a framing violation.
                # Reading at most one byte past it keeps a trailer from
                # growing unused_data or stretching the fetch (CLIP-139).
                if dec.unused_data or raw_read(1):
                    raise NetworkError("trailing data after compressed stream")
                break
            if dec is not None and dec.unconsumed_tail:
                absorb(dec.decompress(dec.unconsumed_tail, 65536))
                continue
            if deadline - time.monotonic() <= 0:
                raise NetworkError("fetch exceeded time bound")
            chunk = raw_read(65536)
            if not chunk:
                break
            if dec is None:
                absorb(chunk)
            else:
                absorb(dec.decompress(chunk, 65536))
        if dec is not None:
            tail = dec.flush(max(room(), 0) + 1) if room() >= 0 else b""
            if tail:
                out.extend(tail)
                if len(out) > max_bytes:
                    raise TooLarge(f"response exceeds {max_bytes} byte bound")
            if not dec.eof:
                raise NetworkError("truncated compressed response")
    except zlib.error as exc:
        raise NetworkError(f"malformed compressed response: {exc}")
    return bytes(out)


def _media_type(content_type):
    return (content_type or "").split(";")[0].strip().lower()


class _BadByteCap(ValueError):
    """Caller-input error: the byte cap is invalid. Typed so fetch_public's
    hop converter re-raises it instead of reclassifying it as a malformed
    response, while the connection cleanup still runs."""


def _byte_cap(max_bytes, ctype):
    """Resolved per-hop size bound; a callable cap sees the content type."""
    if callable(max_bytes):
        max_bytes = max_bytes(_media_type(ctype))
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise _BadByteCap("max_bytes must be a positive int")
    return max_bytes


def fetch_public(url, max_bytes=DEFAULT_MAX_BYTES, timeout=DEFAULT_TIMEOUT,
                 user_agent=UA_BROWSER):
    """Validated, IP-pinned public GET.

    Returns {"url": final URL, "body": bytes (decompressed), "content_type":
    lowercased media type}. max_bytes bounds the body; it may be a callable
    receiving the response content type, returning the int bound. Every
    redirect hop is re-validated; decompression, total bytes, and wall time
    are bounded. Raises NetworkError.
    """
    if not (callable(max_bytes) or isinstance(max_bytes, int) and max_bytes > 0):
        raise ValueError("max_bytes must be a positive int or callable")
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number")
    deadline = time.monotonic() + timeout
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        scheme, host, port, path, infos = validate_url(current, deadline)
        conn, resp = _open_pinned(scheme, host, port, path, infos, user_agent, deadline)
        try:
            status = resp.status
            # The byte-cap callable is caller input, not response data: its
            # typed error re-raises below instead of being reclassified, but
            # inside this try, so the finally still closes the connection.
            cap = _byte_cap(max_bytes, resp.headers.get("Content-Type"))
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                _bounded_read(resp, None, min(1 << 20, cap), deadline)
                if not location:
                    raise NetworkError(f"redirect from {host[:255]} without location")
                current = urllib.parse.urljoin(current, location)
                continue
            if not 200 <= status < 300:
                _bounded_read(resp, None, 1 << 20, deadline)
                raise NetworkError(f"HTTP {status} from {host[:255]}")
            body = _bounded_read(resp, resp.headers.get("Content-Encoding"),
                                 cap, deadline)
            return {"url": current, "body": body,
                    "content_type": _media_type(resp.headers.get("Content-Type"))}
        except _BadByteCap:
            raise
        except (http.client.HTTPException, ValueError) as exc:
            # A hop can fail outside OSError: a chunked body that stops early
            # raises IncompleteRead, and urljoin refuses a malformed redirect
            # Location with ValueError. Callers handle NetworkError; a leaked
            # hop error would abort a whole import batch (CLIP-386).
            raise NetworkError(f"malformed response from {host[:255]}: "
                               f"{str(exc)[:200]}") from exc
        finally:
            conn.close()
    raise NetworkError(f"more than {MAX_REDIRECTS} redirects")


# ------------------------------------------- trusted endpoint transport
# The admin-configured LLM endpoint (clipshelf.interpretation) is a separate
# trust path from public fetch policy: no IP pinning and no destination
# allow-list, but one absolute deadline across DNS, connect, TLS, sends, and
# reads, and every redirect refused before a body read.

class RedirectRefused(urllib.error.URLError):
    """A redirect was refused before its body was read.

    str() is the bare reason: URLError.__str__ would wrap it in
    '<urlopen error ...>', and callers re-word the reason verbatim.
    """

    def __str__(self):
        return str(self.reason)


class _DeadlineConnection(http.client.HTTPConnection):
    """HTTP transport under one absolute deadline.

    DNS wait, address attempts, sends, and response reads share the budget.
    The response wrapper also bounds proxy response headers.
    A resolver thread can outlive the wait but cannot connect or send.
    """

    def __init__(self, *args, deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._create_connection = self._connect_socket

    def _remaining(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("deadline exceeded")
        return remaining

    def _resolve(self, address, family=0, flags=0):
        self._remaining()
        return _resolve_threaded(
            functools.partial(socket.getaddrinfo, *address, family,
                              socket.SOCK_STREAM, 0, flags),
            self._deadline)

    def _connect_socket(self, address, timeout, source_address=None):
        infos = self._resolve(address)
        error = None
        for family, socktype, proto, _canonname, sockaddr in infos:
            self._remaining()
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                if source_address:
                    # Resolve source hostnames within the same budget too.
                    source = self._resolve(
                        (source_address[0] or None, source_address[1]),
                        family, socket.AI_PASSIVE)
                    sock.bind(source[0][4])
                sock.settimeout(self._remaining())
                sock.connect(sockaddr)
                sock.settimeout(self._remaining())
                return sock
            except OSError as exc:
                error = exc
                if sock is not None:
                    sock.close()
        self._remaining()
        if error is not None:
            raise error
        raise OSError("getaddrinfo returns an empty list")

    def send(self, data):
        # Auto-connect must finish before the send timeout is calculated.
        if self.sock is None:
            if not self.auto_open:
                raise http.client.NotConnected()
            self.connect()
        self.sock.settimeout(self._remaining())
        super().send(data)

    def response_class(self, sock, *args, **kwargs):
        resp = http.client.HTTPResponse(sock, *args, **kwargs)
        resp.fp = io.BufferedReader(_DeadlineIO(sock, resp.fp, self._deadline))
        return resp


class _DeadlineHTTPSConnection(_DeadlineConnection, http.client.HTTPSConnection):
    """HTTPS transport with the same deadline for the tunnel and TLS."""

    def connect(self):
        # HTTPConnection.connect uses our resolver and response wrapper for
        # CONNECT. Avoid HTTPSConnection.connect's stale TLS timeout.
        http.client.HTTPConnection.connect(self)
        self.sock.settimeout(self._remaining())
        server_hostname = self._tunnel_host or self.host
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=server_hostname)
        self.sock.settimeout(self._remaining())


class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
    """Opener handler that hands the request deadline to the connection."""

    def __init__(self, deadline):
        super().__init__()
        self._deadline = deadline

    def http_open(self, req):
        return self.do_open(functools.partial(_DeadlineConnection,
                                              deadline=self._deadline), req)


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPS twin of _DeadlineHTTPHandler."""

    def __init__(self, deadline):
        super().__init__()
        self._deadline = deadline

    def https_open(self, req):
        return self.do_open(functools.partial(_DeadlineHTTPSConnection,
                                              deadline=self._deadline), req,
                            context=self._context)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect before urllib reads its body or follows it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise RedirectRefused("redirect refused")


def open_trusted(req, timeout, deadline):
    """Open one request to the trusted endpoint under one absolute deadline.

    The endpoint is admin-configured (clipshelf.interpretation), so this
    applies no IP policy: DNS wait, TCP connect, proxy CONNECT, TLS, sends,
    and response reads share the deadline, and every redirect is refused
    before a body read (RedirectRefused). The caller bounds the response
    body itself.
    """
    opener = urllib.request.build_opener(
        _NoRedirects(), _DeadlineHTTPHandler(deadline),
        _DeadlineHTTPSHandler(deadline))
    return opener.open(req, timeout=timeout)


# ------------------------------------------------- bounded extractor proxy

def _reply(sock, status, reason):
    with contextlib.suppress(OSError):
        sock.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\n"
                     f"Connection: close\r\n\r\n".encode("ascii"))


def _connect_pinned(infos, timeout):
    last = None
    for family, sockaddr in infos:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise NetworkError(f"upstream connect failed: {last}")


def _relay(client, upstream, deadline):
    """Bidirectional tunnel copy with wall-time and byte bounds."""
    seen, socks = 0, [client, upstream]
    while socks:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        ready, _, _ = select.select(socks, [], [], min(left, 30))
        for sock in ready:
            try:
                data = sock.recv(65536)
            except OSError:
                return
            if not data:
                return
            seen += len(data)
            if seen > TUNNEL_CAP:
                return
            try:
                (upstream if sock is client else client).sendall(data)
            except OSError:
                return


_DROP_HEADERS = ("connection", "proxy-connection", "proxy-authorization",
                 "keep-alive", "te", "upgrade")


class _ProxyHandler(socketserver.BaseRequestHandler):
    """One client connection: CONNECT tunnel or absolute-form http forward."""

    def handle(self):
        self.server.track(self.request)
        try:
            if not _SLOTS.acquire(timeout=5):
                _reply(self.request, 503, "busy")
                return
            try:
                self.request.settimeout(TUNNEL_TIMEOUT)
                first, rest = self._read_head()
                self._dispatch(first, rest)
            except (OSError, ValueError, NetworkError) as exc:
                _reply(self.request, 502, "egress refused")
                with contextlib.suppress(Exception):
                    self.request.sendall(f"clipshelf-proxy: {exc}\n".encode()[:512])
            finally:
                _SLOTS.release()
        finally:
            self.server.untrack(self.request)
            with contextlib.suppress(OSError):
                self.request.close()

    def _read_head(self):
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > HDR_CAP:
                raise ValueError("request headers exceed bound")
            chunk = self.request.recv(8192)
            if not chunk:
                raise ValueError("client closed before request")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        return head, rest

    def _dispatch(self, head, rest):
        try:
            method, target, _ver = head.decode("latin1").split(" ", 2)
        except ValueError:
            _reply(self.request, 400, "bad request")
            return
        deadline = time.monotonic() + TUNNEL_TIMEOUT
        if method == "CONNECT":
            host, _, sport = target.rpartition(":")
            port = int(sport) if sport.isdigit() else -1
            if port not in (80, 443):
                _reply(self.request, 403, "port refused")
                return
            infos = resolve_public(host, port, deadline)   # raises NetworkError -> 502
            _reply(self.request, 200, "Connection established")
            try:
                upstream = _connect_pinned(infos, 30)
            except NetworkError:
                return
            try:
                _relay(self.request, upstream, deadline)
            finally:
                upstream.close()
            return
        if method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH") \
                and target.startswith("http://"):
            self._forward_http(method, target, head, rest, deadline)
            return
        _reply(self.request, 405, "only CONNECT or absolute-form http")

    def _forward_http(self, method, target, head, rest, deadline):
        _scheme, host, port, path, infos = validate_url(target, deadline)
        lines = head.decode("latin1").split("\r\n")
        out = [f"{method} {path} HTTP/1.1"]
        clen = 0
        for line in lines[1:]:
            name, _, value = line.partition(":")
            key = name.strip().lower()
            if key in _DROP_HEADERS or key == "host":
                continue
            if key == "content-length":
                clen = int(value.strip())
                if clen < 0 or clen > TUNNEL_CAP:
                    raise ValueError("request body exceeds bound")
            if key == "transfer-encoding":
                raise ValueError("chunked request bodies unsupported")
            out.append(line)
        out += [f"Host: {host}", "Connection: close", ""]
        payload = "\r\n".join(out).encode("latin1") + b"\r\n" + rest[:clen]
        # drain any body bytes read past the header block
        while len(rest) < clen:
            chunk = self.request.recv(min(65536, clen - len(rest)))
            if not chunk:
                break
            rest += chunk
            payload += chunk
        upstream = _connect_pinned(infos, 30)
        try:
            upstream.sendall(payload)
            while len(rest) < clen:      # keep draining if body was long
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                rest += chunk
                upstream.sendall(chunk)
            _relay(self.request, upstream, deadline)   # response back, to EOF
        finally:
            upstream.close()


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tracked = set()       # client sockets with a live handler thread
        self._track_lock = threading.Lock()
        self._closing = False

    def track(self, sock):
        """Register a handler socket. After teardown started, a late handler
        (accepted just before serve_forever exited) gets its socket shut down
        at once so it cannot hold a slot behind a closed egress."""
        with self._track_lock:
            if self._closing:
                late = True
            else:
                self._tracked.add(sock)
                late = False
        if late:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def untrack(self, sock):
        with self._track_lock:
            self._tracked.discard(sock)

    def close_tracked(self):
        """Shut down every open handler socket. daemon_threads never joins,
        so without this a tunnel holder that outlived its job (an orphaned
        extractor grandchild) kept its _SLOTS permit for up to TUNNEL_TIMEOUT
        after egress ended, and later extractor connections saw "503 busy"."""
        with self._track_lock:
            self._closing = True
            live = list(self._tracked)
            self._tracked.clear()
        for sock in live:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


@contextlib.contextmanager
def extractor_egress():
    """Yield a loopback proxy URL that enforces the public-fetch policy on all
    extractor traffic. Bind with fixed --proxy args; never from ambient env."""
    server = _ProxyServer(("127.0.0.1", 0), _ProxyHandler)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.close_tracked()
        server.server_close()


_EXTRACTOR_ENV_KEEP = ("PATH", "HOME", "TZ", "LANG",
                       "XDG_CACHE_HOME", "XDG_CONFIG_HOME")


def extractor_env():
    """Allowlist environment for extractor subprocesses: locale, TZ, search
    paths, and the XDG cache/config dirs yt-dlp and gallery-dl read. Built from
    scratch, never from a copy of os.environ, so server secrets cannot reach
    the third-party parsers, their verbose logs, or their crash dumps."""
    env = {key: os.environ[key] for key in _EXTRACTOR_ENV_KEEP
           if key in os.environ}
    env.update({key: os.environ[key] for key in os.environ
                if key.startswith("LC_")})
    return env


