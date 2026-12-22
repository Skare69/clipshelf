"""Regression for CLIP-297: extractor timeout must kill the whole process
group, and egress teardown must close live tunnel sockets so every _SLOTS
permit returns. Stub shape mirrors validation run #CLIP-298 (job
val-1797971241-b3fffb22): the extractor child spawns a grandchild that opens
one connection to the loopback proxy and then sleeps — the same process shape
as yt-dlp leaving an ffmpeg tunnel holder behind on a TikTok live stream.
Offline: the proxy only ever sees a silent loopback connection; no request is
sent, so no DNS and no upstream connect. Run: python3 test_extractor_group.py
"""
import os
import shutil
import signal
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock as mock
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from clipshelf import acquisition, network

TIMEOUT_S = 5
SLEEP_S = 120

_CHILD = textwrap.dedent("""
    import subprocess, sys, time
    grand = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
    with open(sys.argv[3], "w") as fh:
        fh.write(str(grand.pid))
    time.sleep(%d)
""" % SLEEP_S)

_GRANDCHILD = textwrap.dedent("""
    import socket, sys, time, urllib.parse
    parts = urllib.parse.urlsplit(sys.argv[1])
    sock = socket.create_connection((parts.hostname, parts.port), timeout=10)
    time.sleep(%d)
""" % SLEEP_S)


def _pid_state(pid):
    """State letter from /proc/<pid>/stat, or None when the pid is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    tail = data.rsplit(b")", 1)[-1].split()
    return tail[0].decode() if tail else None


def _pid_alive(pid):
    """True only for a running pid. A zombie never gets reaped by this
    container's PID 1, so 'alive' must not count one."""
    state = _pid_state(pid)
    return state is not None and state != "Z"


def _wait_until(predicate, deadline_s=10.0, interval=0.05):
    limit = time.monotonic() + deadline_s
    while time.monotonic() < limit:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class ExtractorTimeoutKillsGroup(unittest.TestCase):
    """One stub-grandchild run per egress session; assertions follow the
    CLIP-297 acceptance: no descendant survives the timeout, and _SLOTS
    returns to TUNNEL_SLOTS after extractor_egress() exits."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="clipshelf-extractor-group-")
        self.child = os.path.join(self.tmp, "stub_child.py")
        self.grand = os.path.join(self.tmp, "stub_grandchild.py")
        self.pidfile = os.path.join(self.tmp, "grandchild.pid")
        with open(self.child, "w") as fh:
            fh.write(_CHILD)
        with open(self.grand, "w") as fh:
            fh.write(_GRANDCHILD)

    def tearDown(self):
        # stop only the stub sleeper this test started, if it leaked
        try:
            with open(self.pidfile) as fh:
                pid = int(fh.read().strip())
        except (OSError, ValueError):
            pid = None
        if pid and _pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_stub(self, runner):
        with network.extractor_egress() as proxy:
            before = network._SLOTS._value
            self.assertEqual(before, network.TUNNEL_SLOTS,
                             "egress starts with every slot free")
            with mock.patch.object(acquisition, "EXTRACTOR_TIMEOUT", TIMEOUT_S):
                result = runner([sys.executable, self.child, self.grand,
                                 proxy, self.pidfile])
        pid = self._grandchild_pid()
        self.assertTrue(pid, "stub did not record the grandchild pid")
        self.assertTrue(_wait_until(lambda: not _pid_alive(pid)),
                        f"grandchild {pid} survived the timeout")
        freed = _wait_until(lambda: network._SLOTS._value == network.TUNNEL_SLOTS)
        self.assertTrue(freed, f"slots after egress exit {network._SLOTS._value} "
                               f"of {network.TUNNEL_SLOTS}")
        return result

    def _grandchild_pid(self):
        try:
            with open(self.pidfile) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def test_run_extractor_timeout_kills_group_and_frees_slots(self):
        def runner(argv):
            return acquisition._run_extractor(argv)

        code, err = self._run_stub(runner)
        self.assertEqual(code, 124)
        self.assertIn(f"exceeded {TIMEOUT_S}s time bound", err)

    def test_run_listing_timeout_kills_group_and_frees_slots(self):
        def runner(argv):
            # _run_listing's EXTRACTOR_TIMEOUT default binds at def time; its
            # callers pass the bound explicitly, so the test does too.
            return acquisition._run_listing(argv, TIMEOUT_S)

        code, out, err = self._run_stub(runner)
        self.assertEqual(code, 124)
        self.assertEqual(out, b"")
        self.assertIn(f"exceeded {TIMEOUT_S}s time bound", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
