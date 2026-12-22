"""Regression for CLIP-297 and its send-back review:

- an extractor timeout kills the whole process group, so yt-dlp's ffmpeg
  grandchild dies with the job (stub shape of a TikTok live stream);
- the stub grandchild must really connect and hold a permit before the kill,
  so the "slots return to 16" assertion can fail;
- egress teardown (close_tracked) frees the permit of a tunnel holder the
  group kill cannot reach — one that escaped the group, e.g. via setsid;
- the late-handler branch of track() shuts down a socket accepted at teardown;
- the timeout still kills the direct child on hosts without os.killpg;
- any communicate failure (not only TimeoutExpired) kills the group, the
  same cleanup subprocess.run guarantees for its child.

Offline: the proxy only ever sees silent loopback connections; no request is
sent, so no DNS and no upstream connect. Run: python3 test_extractor_group.py
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import unittest.mock as mock
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from clipshelf import acquisition, network

TIMEOUT_S = 5
SLEEP_S = 120

# stub extractor: spawns the grandchild, records its pid, sleeps past the bound
_CHILD = textwrap.dedent("""
    import subprocess, sys, time
    grand = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2],
                              sys.argv[4]])
    open(sys.argv[3], "w").write(str(grand.pid))
    time.sleep(%d)
""" % SLEEP_S)

# grandchild: one silent connection to the loopback proxy, like ffmpeg's
# CONNECT tunnel; argv: proxy status-file
_GRANDCHILD = textwrap.dedent("""
    import socket, sys, time, urllib.parse
    parts = urllib.parse.urlsplit(sys.argv[1])
    sock = socket.create_connection((parts.hostname, parts.port), timeout=10)
    open(sys.argv[2], "w").write("connected")
    time.sleep(%d)
""" % SLEEP_S)

# holder: a silent connection from a process NO group kill can reach (the
# shape of a grandchild that escaped via setsid); argv: proxy pid-file
# status-file
_HOLDER = textwrap.dedent("""
    import os, socket, sys, time, urllib.parse
    open(sys.argv[2], "w").write(str(os.getpid()))
    parts = urllib.parse.urlsplit(sys.argv[1])
    sock = socket.create_connection((parts.hostname, parts.port), timeout=10)
    open(sys.argv[3], "w").write("connected")
    time.sleep(%d)
""" % SLEEP_S)

# sleeper: the extractor child itself, for failure-injection runs
_SLEEPER = textwrap.dedent("""
    import os, sys, time
    open(sys.argv[1], "w").write(str(os.getpid()))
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
    """One stub run per egress session; the assertions follow the CLIP-297
    acceptance: no descendant survives the timeout, a permit is provably held
    while a holder lives, and _SLOTS returns to TUNNEL_SLOTS after
    extractor_egress() exits."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="clipshelf-extractor-group-")
        self.child = os.path.join(self.tmp, "stub_child.py")
        self.grand = os.path.join(self.tmp, "stub_grandchild.py")
        self.holder = os.path.join(self.tmp, "stub_holder.py")
        self.sleeper = os.path.join(self.tmp, "stub_sleeper.py")
        self.child_pid = os.path.join(self.tmp, "grandchild.pid")
        self.child_status = os.path.join(self.tmp, "grandchild.status")
        self.holder_pid = os.path.join(self.tmp, "holder.pid")
        self.holder_status = os.path.join(self.tmp, "holder.status")
        self.sleeper_pid = os.path.join(self.tmp, "sleeper.pid")
        for path, body in ((self.child, _CHILD), (self.grand, _GRANDCHILD),
                           (self.holder, _HOLDER), (self.sleeper, _SLEEPER)):
            with open(path, "w") as fh:
                fh.write(body)

    def tearDown(self):
        # stop only the stub sleepers this test started, if one leaked
        for pidfile in (self.child_pid, self.holder_pid, self.sleeper_pid):
            pid = self._read_pid(pidfile)
            if pid and _pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read_pid(self, pidfile):
        try:
            with open(pidfile) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def _wait_connected(self, statusfile):
        def connected():
            try:
                with open(statusfile) as fh:
                    return fh.read().strip() == "connected"
            except OSError:
                return False
        self.assertTrue(_wait_until(connected),
                        "stub never connected to the loopback proxy")

    def _run_stub(self, runner):
        """Run the stub extractor through runner() inside one egress session
        and require the full leak-free contract: the grandchild connected, a
        tunnel permit was held while it lived, the group kill reaped it, and
        every slot returned after egress exit."""
        samples = []
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                samples.append(network._SLOTS._value)
                time.sleep(0.02)

        with network.extractor_egress() as proxy:
            self.assertEqual(network._SLOTS._value, network.TUNNEL_SLOTS,
                             "egress starts with every slot free")
            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
            try:
                with mock.patch.object(acquisition, "EXTRACTOR_TIMEOUT",
                                       TIMEOUT_S):
                    result = runner([sys.executable, self.child, self.grand,
                                     proxy, self.child_pid, self.child_status])
            finally:
                stop.set()
                watcher.join(timeout=2)
        pid = self._read_pid(self.child_pid)
        self.assertTrue(pid, "stub did not record the grandchild pid")
        self.assertTrue(_wait_until(lambda: not _pid_alive(pid)),
                        f"grandchild {pid} survived the timeout")
        self._wait_connected(self.child_status)
        self.assertEqual(min(samples), network.TUNNEL_SLOTS - 1,
                         "no tunnel permit was taken while the holder lived")
        freed = _wait_until(lambda: network._SLOTS._value == network.TUNNEL_SLOTS)
        self.assertTrue(freed, f"slots after egress exit {network._SLOTS._value} "
                               f"of {network.TUNNEL_SLOTS}")
        return result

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

    def test_teardown_frees_slot_held_outside_the_killed_group(self):
        """A tunnel holder the group kill cannot reach (an escaped setsid
        grandchild) releases its permit only through close_tracked at egress
        teardown. The group-kill tests cannot see loss of that cleanup: their
        killed holder closes its own socket — this one survives the exit."""
        with network.extractor_egress() as proxy:
            holder = subprocess.Popen([sys.executable, self.holder, proxy,
                                       self.holder_pid, self.holder_status])
            self.addCleanup(holder.wait)
            self._wait_connected(self.holder_status)
            self.assertTrue(_wait_until(lambda: network._SLOTS._value ==
                                        network.TUNNEL_SLOTS - 1),
                            "the holder never took a tunnel permit")
        freed = _wait_until(lambda: network._SLOTS._value == network.TUNNEL_SLOTS)
        self.assertTrue(freed, f"slots after egress exit {network._SLOTS._value} "
                               f"of {network.TUNNEL_SLOTS}: a holder outside the "
                               "killed group kept its permit")

    def test_late_handler_socket_is_shut_down_after_teardown(self):
        """track() after close_tracked() — a handler accepted while
        serve_forever was already exiting — must shut the socket down at once,
        not register it behind a closed egress where it would hold a permit."""
        client, server_end = socket.socketpair()
        try:
            server = network._ProxyServer(("127.0.0.1", 0), network._ProxyHandler)
            try:
                server.close_tracked()
                server.track(server_end)
                server_end.settimeout(2)
                self.assertEqual(server_end.recv(8), b"",
                                 "late handler socket was not shut down")
                self.assertNotIn(server_end, server._tracked)
            finally:
                server.server_close()
        finally:
            client.close()
            server_end.close()

    @unittest.skipUnless(hasattr(os, "killpg"),
                         "needs os.killpg to simulate its absence")
    def test_timeout_kills_child_without_killpg(self):
        """Windows is a shipped host without os.killpg; the timeout must still
        return 124 and kill the direct child through the Popen fallback."""
        with mock.patch.object(os, "killpg", None), \
                mock.patch.object(acquisition, "EXTRACTOR_TIMEOUT", TIMEOUT_S):
            code, err = acquisition._run_extractor(
                [sys.executable, self.sleeper, self.sleeper_pid])
        self.assertEqual(code, 124)
        self.assertIn(f"exceeded {TIMEOUT_S}s time bound", err)
        pid = self._read_pid(self.sleeper_pid)
        self.assertTrue(pid, "stub did not record the child pid")
        self.assertTrue(_wait_until(lambda: not _pid_alive(pid)),
                        f"extractor child {pid} survived a timeout "
                        "without killpg")

    def test_group_killed_when_communicate_fails(self):
        """Any communicate failure (interrupt, buffering error) must kill the
        group exactly like subprocess.run kills its child; killing only on
        TimeoutExpired leaked a sleeping extractor."""
        real_communicate = subprocess.Popen.communicate
        state = {"failed": False}

        def fail_once(proc, timeout=None):
            if not state["failed"]:
                state["failed"] = True
                # wait for the child to record its pid, or the kill would win
                # the race and the leak could never be observed
                _wait_until(lambda: self._read_pid(self.sleeper_pid) is not None)
                raise OSError("simulated pipe failure during communicate")
            return real_communicate(proc, timeout=timeout)

        class FailOncePopen(subprocess.Popen):
            communicate = fail_once

        with mock.patch.object(subprocess, "Popen", FailOncePopen):
            with self.assertRaises(OSError):
                acquisition._run_grouped(
                    [sys.executable, self.sleeper, self.sleeper_pid], 900)
        pid = self._read_pid(self.sleeper_pid)
        self.assertTrue(pid, "stub did not record the child pid")
        self.assertTrue(_wait_until(lambda: not _pid_alive(pid)),
                        f"extractor child {pid} leaked after a "
                        "communicate failure")


if __name__ == "__main__":
    unittest.main(verbosity=2)
