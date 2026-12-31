"""clipshelf entry: standard Django management commands plus Waitress serve.

Usage:
  python clipshelf.py <django-command> [args...]
      # check, migrate, worker [--once], bootstrap_admin --email EMAIL,
      # import_library --user EMAIL --input library.json, test, shell, ...
  python clipshelf.py serve [host][:port]
      # one-process production Waitress server (default 127.0.0.1:8000)

serve and ordinary commands hold the shared data lock; a command that takes
the exclusive one itself declares owns_data_lock = True on its Command class;
check/test run unlocked.
"""
import logging
import os
import threading
import time
from contextlib import nullcontext

log = logging.getLogger(__name__)


def _bind(arg):
    """'host:port', 'host', ':port', '[v6]:port' -> (host, port); local default."""
    host, sep, port = arg.rpartition(":")
    if not sep:
        host, port = arg, ""
    try:
        port = int(port) if port else 8000
    except ValueError:
        raise SystemExit(f"clipshelf serve: bad host:port {arg!r}")
    if not 1 <= port <= 65535:
        raise SystemExit(f"clipshelf serve: port {port} out of range")
    return host.strip("[]") or "127.0.0.1", port


def _migrate():
    """Bring the schema up before a long-running role starts.

    A fresh deployment starts with an empty data directory; web and worker
    apply migrations themselves so a first run needs no operator command.
    """
    from django.core.management import call_command
    from django.db import OperationalError
    from clipshelf.management.locks import data_lock

    with data_lock():
        # ponytail: web and worker may start at the same moment against one
        # SQLite file; the one that loses the write lock retries instead of
        # coordinating. Five tries covers two local processes — if a deployment
        # ever starts more, take an flock in DATA_DIR instead.
        for attempt in range(5):
            try:
                return call_command("migrate", verbosity=0)
            except OperationalError:
                if attempt == 4:
                    raise
                time.sleep(2)


def _proxy_kwargs():
    """Waitress kwargs: honor scheme and client address from the trusted proxy.

    The client address needs a trusted_proxy_headers entry for x-forwarded-
    for, or Django keeps seeing the proxy's own address and every client of
    the proxy shares one per-address budget (10 failed logins per minute, 30
    failed key attempts per hour): one client's failures then keep all users
    of the proxy out. The count stays at 1, so only the rightmost entry —
    the address the trusted proxy itself received the request from — is
    honored and a client's own forged entry cannot win.

    Waitress's own clearing of forwarded headers stays off: it removes them
    before any app code runs, so with the clearing on, nothing can see the
    X-Forwarded-Proto that causes the 301 loop. _forwarded_scheme_app below
    drops the same headers instead, after its warning check.
    """
    from django.conf import settings

    if not settings.CLIPSHELF_TRUSTED_PROXY:
        return {"clear_untrusted_proxy_headers": False}
    return {
        "trusted_proxy": settings.CLIPSHELF_TRUSTED_PROXY,
        "trusted_proxy_count": 1,
        "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
        "clear_untrusted_proxy_headers": False,
    }


# The proxy headers waitress clears by default; the wrapper drops the same set.
_FORWARDED_HEADERS = (
    "HTTP_X_FORWARDED_FOR",
    "HTTP_X_FORWARDED_HOST",
    "HTTP_X_FORWARDED_PORT",
    "HTTP_X_FORWARDED_PROTO",
    "HTTP_X_FORWARDED_BY",
    "HTTP_FORWARDED",
)
# One entry per warned peer. The cap bounds the set and the warning log when
# many distinct peers forge X-Forwarded-Proto: https. Waitress serves each
# request on its own worker thread, so the size check and the add sit under
# one lock: two threads can otherwise both pass a set one slot short of the
# cap and push it past the bound.
_WARNED_UNTRUSTED_PEERS_MAX = 256
_warned_untrusted_peers: set[str] = set()
_warned_untrusted_peers_lock = threading.Lock()


def _forwarded_scheme_app(application):
    """Drop forwarded headers from untrusted peers; warn on the 301-loop case.

    The same trust rule as waitress's own clearing: only CLIPSHELF_TRUSTED_PROXY
    may set the request scheme and the client address, and no forwarded header
    reaches Django from any other peer. Waitress applies that rule before
    this wrapper runs. It rewrites REMOTE_ADDR to the trusted proxy's
    X-Forwarded-For client and sets wsgi.url_scheme from the proxy's
    X-Forwarded-Proto, and the wrapper stores that scheme in the raw
    X-Forwarded-Proto as well, because Django compares the raw header value
    with "https" exactly. A trusted peer therefore reaches this wrapper as
    the variable's address, or as that client behind a wsgi.url_scheme of
    https.
    When the https redirect is on, a peer whose https announcement waitress
    did not honor still loops. The log names it once, with its address and
    the variable, so the operator can set CLIPSHELF_TRUSTED_PROXY to the
    address the app really sees (docs/install.md "Deploy on the NAS"). The
    once-per-peer set stops at _WARNED_UNTRUSTED_PEERS_MAX entries, so a
    flood of forged announcements cannot grow the set or the log.
    """

    def app(environ, start_response):
        from django.conf import settings

        trusted = settings.CLIPSHELF_TRUSTED_PROXY
        peer = environ.get("REMOTE_ADDR", "")
        # Waitress honored the forwarded headers of the variable's peer only.
        # It rewrote REMOTE_ADDR to that peer's X-Forwarded-For client and set
        # wsgi.url_scheme from its X-Forwarded-Proto before this wrapper ran.
        # A peer behind an https scheme is therefore the trusted proxy's
        # client, not a peer that bypasses the proxy.
        if peer == trusted or environ.get("wsgi.url_scheme") == "https":
            # The trusted proxy keeps its X-Forwarded-Proto (waitress already
            # set the scheme from it) and its X-Forwarded-For (waitress already
            # set REMOTE_ADDR from its rightmost entry); every other forwarded
            # header goes.
            for name in _FORWARDED_HEADERS:
                if name not in ("HTTP_X_FORWARDED_PROTO", "HTTP_X_FORWARDED_FOR"):
                    environ.pop(name, None)
            # Waitress honored these two headers and resolved them into
            # wsgi.url_scheme and REMOTE_ADDR before this wrapper ran; the
            # raw values keep the proxy's own case and spelling ("HTTPS"
            # stays "HTTPS"), and Django's SECURE_PROXY_SSL_HEADER compares
            # the raw value with "https" exactly. The wrapper therefore keeps
            # no raw forwarded value at all: both Django-facing headers are
            # rewritten from waitress's verdict, so a disagreement is not
            # possible. wsgi.url_scheme is mandatory in a WSGI environ
            # (PEP 3333), so the verdict lookup is a strict one.
            if "HTTP_X_FORWARDED_PROTO" in environ:
                environ["HTTP_X_FORWARDED_PROTO"] = environ["wsgi.url_scheme"]
            if "HTTP_X_FORWARDED_FOR" in environ:
                environ["HTTP_X_FORWARDED_FOR"] = environ["REMOTE_ADDR"]
        else:
            if (
                environ.get("HTTP_X_FORWARDED_PROTO", "").lower() == "https"
                and getattr(settings, "SECURE_SSL_REDIRECT", False)
            ):
                # The membership, size and add checks share one lock: each
                # request runs on its own waitress worker thread, and two of
                # them can otherwise both pass a set one slot short of the
                # cap. The log call stays outside the lock.
                with _warned_untrusted_peers_lock:
                    new_peer = (
                        peer not in _warned_untrusted_peers
                        and len(_warned_untrusted_peers) < _WARNED_UNTRUSTED_PEERS_MAX
                    )
                    if new_peer:
                        _warned_untrusted_peers.add(peer)
                if new_peer:
                    log.warning(
                        "Request from untrusted peer %s announces X-Forwarded-Proto: "
                        "https, but CLIPSHELF_TRUSTED_PROXY names %s, so the request "
                        "stays plain http for Django and the https redirect loops. "
                        "Set CLIPSHELF_TRUSTED_PROXY to the address the app sees for "
                        "the proxy (docs/install.md).",
                        peer,
                        trusted or "(unset)",
                    )
            for name in _FORWARDED_HEADERS:
                environ.pop(name, None)
        return application(environ, start_response)

    return app


def _serve(host, port):
    from django.conf import settings

    from clipshelf.management.locks import data_lock
    from clipshelf.project.wsgi import application
    from waitress import serve
    if (
        settings.CLIPSHELF_ORIGIN.startswith("https://")
        and not settings.DEBUG
        and not settings.CLIPSHELF_TRUSTED_PROXY
    ):
        # An https origin turns on the https redirect (settings.py); without a
        # trusted proxy, waitress clears X-Forwarded-Proto, Django keeps seeing
        # plain http, and every page answers a 301 to itself — a loop no page
        # except /healthz can escape. Fail at boot and name the fix instead.
        raise SystemExit(
            "clipshelf serve: CLIPSHELF_ORIGIN is https:// but CLIPSHELF_TRUSTED_PROXY "
            "is unset, so every page would redirect to itself forever. Set "
            "CLIPSHELF_TRUSTED_PROXY to the proxy's IP address as the app sees it "
            "(docs/install.md)."
        )
    with data_lock():  # shared: a concurrent backup must not snapshot mid-serve
        print(f"clipshelf on http://{host}:{port} (Ctrl+C stops)")
        # channel_timeout covers the slowest admin request: the model capability
        # check talks to the configured endpoint and a local model can be slow.
        # The body cap keeps waitress from buffering its unauthenticated 1 GiB
        # default per connection before Django's own 413 can answer; the extra
        # 1 MiB covers multipart overhead around the import ceiling.
        serve(
            _forwarded_scheme_app(application),
            host=host,
            port=port,
            channel_timeout=900,
            max_request_body_size=settings.CLIPSHELF_MAX_IMPORT_BYTES + 1024 * 1024,
            **_proxy_kwargs(),
        )


def main(argv):
    # Everything this process writes (database, WAL/SHM sidecars, assets,
    # backups) is private to the running account; pin the umask so an
    # operator shell default of 0022 cannot publish it as 0644/0755.
    os.umask(0o077)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clipshelf.project.settings")
    import django
    django.setup()
    if argv[:1] == ["serve"]:
        _migrate()
        return _serve(*_bind(argv[1] if len(argv) > 1 else ""))
    if argv[:1] == ["worker"]:
        _migrate()
    # check/test need no lock. A command that takes the exclusive data lock
    # itself declares owns_data_lock; wrapping it in the shared lock would
    # die on the nesting RuntimeError. Unknown commands keep the shared lock.
    name = argv[0] if argv else ""
    if name in ("check", "test"):
        lock = nullcontext()
    else:
        from django.core.management import get_commands, load_command_class
        app = get_commands().get(name)
        if app is not None and getattr(load_command_class(app, name), "owns_data_lock", False):
            lock = nullcontext()
        else:
            from clipshelf.management.locks import data_lock
            lock = data_lock()
    with lock:
        from django.core.management import execute_from_command_line
        execute_from_command_line(["clipshelf.py", *argv])
