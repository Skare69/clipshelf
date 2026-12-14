import contextlib
import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# The coverage hook and its static fallback need the full module name.
import scripts.lock_deps as lock_deps

PINS = {"demo": "1.0", "other-pkg": "2.0"}


def fake_pip(broken_platform, mode, normalized=None):
    """subprocess.run stand-in for `pip download`: one platform fails or skips a wheel.
    `normalized` maps a pin name to the wheel-filename version pip actually
    writes (PEP 440 normalized, e.g. metadata 1.0 releases as demo-1.0.0-...whl)."""
    def run(cmd, **kwargs):
        dest = Path(cmd[cmd.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        broken = broken_platform in cmd
        if broken and mode == "fail":
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: no matching distribution")
        tag = "-".join(p for i, p in enumerate(cmd) if cmd[i - 1] == "--platform")
        py = cmd[cmd.index("--python-version") + 1]
        cp = f"cp{py.replace('.', '')}"
        for n, v in PINS.items():
            if broken and n == "other-pkg":
                continue
            fv = (normalized or {}).get(n, v)
            (dest / f"{n.replace('-', '_')}-{fv}-{cp}-{cp}-{tag}.whl").write_bytes(
                f"{py}:{tag}".encode())
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return run


class MakeTests(unittest.TestCase):
    def make(self, run, pins=None):
        pins = dict(PINS) if pins is None else dict(pins)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "requirements.lock"
            with patch.object(lock_deps, "resolve", return_value=lock_deps.Resolution(
                    pins=pins, yanked=set(), gated=pins)), \
                    patch.object(lock_deps.subprocess, "run", side_effect=run):
                try:
                    lock_deps.make("python", Path("requirements.txt"), out)
                except SystemExit as e:
                    return None, str(e.code)
            return out.read_text(encoding="utf-8"), None

    def wheel_pip(self, filename_version):
        """subprocess.run stand-in whose wheel FILENAME spells demo's version
        differently from the resolved pin (yt-dlp uploaded 2026.12.06 but
        named the wheel file 2026.12.6); the other pins keep their spelling."""
        def run(cmd, **kwargs):
            dest = Path(cmd[cmd.index("-d") + 1])
            dest.mkdir(parents=True, exist_ok=True)
            tag = "-".join(p for i, p in enumerate(cmd) if cmd[i - 1] == "--platform")
            py = cmd[cmd.index("--python-version") + 1]
            cp = f"cp{py.replace('.', '')}"
            for n, v in PINS.items():
                spelling = filename_version if n == "demo" else v
                (dest / f"{n.replace('-', '_')}-{spelling}-{cp}-{cp}-{tag}.whl").write_bytes(
                    f"{py}:{tag}".encode())
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return run

    def test_any_platform_without_wheels_aborts_before_writing(self):
        for mode in ("fail", "skip"):
            with self.subTest(mode=mode):
                lock, err = self.make(fake_pip("manylinux2014_aarch64", mode))
                self.assertIsNone(lock)
                self.assertIn("aarch64", err)
                self.assertIn("lock not written", err)

    def test_wheel_filename_normalization_matches_pin(self):
        # pip writes PEP 440 normalized versions into wheel filenames: the
        # metadata pin 1.0 releases as demo-1.0.0-...whl (PyPI case:
        # pin 2026.12.06, filename 2026.12.6). make must still collect the
        # pin's hashes and write the lock with the metadata pin.
        lock, err = self.make(fake_pip("no-such-platform", "fail",
                                       normalized={"demo": "1.0.0"}))
        self.assertIsNone(err)
        self.assertIn("demo==1.0 \\", lock.splitlines())

    def test_all_platforms_hash_every_pin(self):
        lock, err = self.make(fake_pip("no-such-platform", "fail"))
        self.assertIsNone(err)
        lines = lock.splitlines()
        expected = [
            hashlib.sha256(f"{py}:{'-'.join(plats)}".encode()).hexdigest()
            for py, plats in lock_deps.PY_PLATFORM_SETS
        ]
        for n, v in PINS.items():
            start = lines.index(f"{n}=={v} \\") + 1
            hashes = []
            while start < len(lines) and lines[start].lstrip().startswith("--hash=sha256:"):
                hashes.append(lines[start].split()[0].removeprefix("--hash=sha256:"))
                start += 1
            self.assertCountEqual(hashes, expected)

    def test_filename_version_spelled_differently_still_hashes(self):
        # yt-dlp uploaded 2026.12.06 but names the wheel file 2026.12.6: the
        # PEP 440-equal spellings must collect hashes and write the pin in
        # the resolver's spelling, never abort with "no wheel"
        pins = dict(PINS, demo="2026.12.06")
        lock, err = self.make(self.wheel_pip("2026.12.6"), pins=pins)
        self.assertIsNone(err)
        self.assertIn("demo==2026.12.06 \\", lock)
        lines = lock.splitlines()
        start = lines.index("demo==2026.12.06 \\") + 1
        hashes = []
        while start < len(lines) and lines[start].lstrip().startswith("--hash=sha256:"):
            hashes.append(lines[start])
            start += 1
        self.assertEqual(len(hashes), len(lock_deps.PY_PLATFORM_SETS))

    def test_filename_version_other_release_still_aborts(self):
        # a wheel file of a genuinely different version is no wheel for the
        # pin: the lock stays unwritten
        pins = dict(PINS, demo="2026.12.06")
        lock, err = self.make(self.wheel_pip("2026.12.7"), pins=pins)
        self.assertIsNone(lock)
        self.assertIn("demo", err)
        self.assertIn("no wheel", err)
        self.assertIn("lock not written", err)

    def test_filename_version_not_pep440_falls_back_to_string(self):
        # a non-PEP 440 filename version cannot match anything: the string
        # fallback refuses it instead of raising
        pins = dict(PINS, demo="2.0")
        lock, err = self.make(self.wheel_pip("2.0notapep440"), pins=pins)
        self.assertIsNone(lock)
        self.assertIn("no wheel", err)
        self.assertIn("lock not written", err)

    def test_reports_pin_count_on_stdout(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lock, err = self.make(fake_pip("no-such-platform", "fail"))
        self.assertIsNone(err)
        wrote = out.getvalue().splitlines()[1]
        self.assertTrue(wrote.startswith("wrote ") and wrote.endswith(" with 2 pins"),
                        wrote)

    def test_main_uses_default_out(self):
        calls = []
        with patch.object(lock_deps, "make",
                          lambda *a, **k: calls.append((a, k))), \
                patch.object(lock_deps.sys, "argv", ["lock_deps.py", "make"]):
            lock_deps.main()
        self.assertEqual(calls[0][0],
                         (sys.executable, Path("requirements.txt"),
                          Path("requirements.lock"), None))


class DryRunTests(unittest.TestCase):
    REPORT = [{"is_yanked": True, "metadata": {"name": "Demo_Pkg", "version": "1.2.3"}},
              {"metadata": {"name": "other-pkg", "version": "2.0"}}]

    def test_dry_run(self):
        cmds = []
        with tempfile.TemporaryDirectory() as d:
            def run(cmd, **kwargs):
                cmds.append(cmd)
                report = Path(cmd[cmd.index("--report") + 1])
                report.write_text(json.dumps({"install": self.REPORT}), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(lock_deps.subprocess, "run", side_effect=run):
                pins, yanked = lock_deps.dry_run("python", Path("requirements.txt"),
                                                 Path(d), [])

        self.assertEqual(cmds, [["python", "-m", "pip", "install", "--dry-run",
                                 "--report", str(Path(d) / "report.json"),
                                 "--ignore-installed", "-r", "requirements.txt"]])
        self.assertEqual(pins, {"demo-pkg": "1.2.3", "other-pkg": "2.0"})
        self.assertEqual(yanked, {"demo-pkg"})


class CheckTests(unittest.TestCase):
    LOCK = ("demo==1.0 \\\n"
            "    --hash=sha256:aaaa\n"
            "tzdata==2026.5 \\\n"
            "    --hash=sha256:bbbb\n")
    REQ = 'demo>=0.9\ntzdata; sys_platform == "win32"\n'

    def check(self, report_items=None, req_text=None, lock_text=None):
        """Run check() with resolve patched to raise (check must never resolve)
        and each per-platform pip install succeeding while writing the given
        report items; returns (code, output, resolve mock)."""
        if report_items is None:
            report_items = [
                {"is_yanked": False, "metadata": {"name": "demo", "version": "1.0"}},
                {"is_yanked": False, "metadata": {"name": "tzdata", "version": "2026.5"}},
            ]
        req_text = req_text or self.REQ
        lock_text = lock_text or self.LOCK
        with tempfile.TemporaryDirectory() as d:
            req = Path(d) / "requirements.txt"
            req.write_text(req_text, encoding="utf-8")
            lock = Path(d) / "requirements.lock"
            lock.write_text(lock_text, encoding="utf-8")

            def run(cmd, **kwargs):
                report = Path(cmd[cmd.index("--report") + 1])
                report.write_text(json.dumps({"install": report_items}),
                                  encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            out = io.StringIO()
            with patch.object(lock_deps, "resolve",
                              side_effect=AssertionError("live resolution in check")) as res_mock, \
                    patch.object(lock_deps.subprocess, "run", side_effect=run), \
                    contextlib.redirect_stdout(out):
                code = lock_deps.check("python", req, lock)
            return code, out.getvalue(), res_mock

    def test_passes_when_upstream_shipped_a_newer_patch(self):
        # the point of the split: a patch released after the merge cannot fail
        # the deterministic gate, because check never resolves
        code, out, res_mock = self.check(
            [{"is_yanked": False, "metadata": {"name": "demo", "version": "1.0"}}],
            req_text="demo>=0.9\n",
            lock_text="demo==1.0 \\\n    --hash=sha256:aaaa\n")
        self.assertEqual(code, 0)
        self.assertIn("ok: 1 pins cover requirements.txt", out)
        res_mock.assert_not_called()

    def test_missing_requirement_fails(self):
        code, out, _ = self.check(
            req_text="demo>=0.9\nother-pkg>=1\n",
            lock_text="demo==1.0 \\\n    --hash=sha256:aaaa\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("missing from lock: other-pkg", out)
        self.assertNotIn("suggested subject", out)

    def test_unparseable_requirement_line_fails(self):
        code, out, _ = self.check(
            req_text="demo @ https://example.invalid/demo.tar.gz\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("unparseable requirement line: "
                      "demo @ https://example.invalid/demo.tar.gz", out)

    def test_lock_version_outside_range_fails(self):
        # the shipped pin must satisfy the whole range, upper bound included
        code, out, _ = self.check(req_text="demo>=0.9,<1.0\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("outside range: demo==1.0 does not satisfy >=0.9,<1.0", out)

    def test_raised_floor_above_lock_fails(self):
        # a security floor raised above the shipped pin must fail CI until a
        # make run regenerates the lock (CLIP-116: the name-only gate kept
        # shipping it)
        code, out, _ = self.check(req_text="demo>=1.1\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("outside range: demo==1.0 does not satisfy >=1.1", out)

    def test_invalid_specifier_fails(self):
        # a typo'd range is a gate problem, not a traceback
        code, out, _ = self.check(req_text="demo>=banana\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("invalid specifier: demo >=banana", out)

    def test_inline_comment_in_requirement_passes(self):
        # pip's requirement-file reader strips a comment that whitespace
        # precedes; the gate must judge the same line pip accepts
        code, out, _ = self.check(req_text="demo>=0.9  # supported series\n")
        self.assertEqual(code, 0)
        self.assertIn("ok: 2 pins cover requirements.txt", out)

    def test_parenthesized_range_passes(self):
        # PEP 508 lets parens wrap the whole version range
        code, out, _ = self.check(req_text="demo (>=0.9)\n")
        self.assertEqual(code, 0)
        self.assertIn("ok: 2 pins cover requirements.txt", out)

    def test_pin_without_hash_fails(self):
        code, out, _ = self.check(req_text="demo>=0.9\n",
                                  lock_text="demo==1.0\n")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("no hash for pin: demo", out)

    def test_yanked_pin_in_platform_report_fails(self):
        # the carried win32-only tzdata pin: yanked upstream, invisible to the
        # Linux resolution, visible only in the per-platform pip report
        code, out, _ = self.check([
            {"is_yanked": False, "metadata": {"name": "demo", "version": "1.0"}},
            {"is_yanked": True, "metadata": {"name": "tzdata", "version": "2026.5"}},
        ])
        self.assertEqual(code, 1)
        self.assertIn("yanked: tzdata==2026.5", out)

    def test_clean_platform_report_passes(self):
        code, out, res_mock = self.check([
            {"is_yanked": False, "metadata": {"name": "demo", "version": "1.0"}},
            {"is_yanked": False, "metadata": {"name": "tzdata", "version": "2026.5"}},
        ])
        self.assertEqual(code, 0)
        self.assertIn("ok: 2 pins cover requirements.txt", out)
        res_mock.assert_not_called()


class DriftTests(unittest.TestCase):
    LOCK = ("demo==1.0 \\\n"
            "    --hash=sha256:aaaa\n"
            "tzdata==2026.5 \\\n"
            "    --hash=sha256:bbbb\n")
    DJANGO_LOCK = ("django==6.1.3 \\\n"
                   "    --hash=sha256:cccc\n"
                   "tzdata==2026.5 \\\n"
                   "    --hash=sha256:bbbb\n")

    def drift(self, pins, req_text="demo>=0.9\n", lock_text=None, gated=None):
        """Run drift() with resolve patched to the given live resolution and
        subprocess patched to raise (drift runs no pip)."""
        lock_text = lock_text or self.LOCK
        with tempfile.TemporaryDirectory() as d:
            req = Path(d) / "requirements.txt"
            req.write_text(req_text, encoding="utf-8")
            lock = Path(d) / "requirements.lock"
            lock.write_text(lock_text, encoding="utf-8")
            out = io.StringIO()
            with patch.object(lock_deps, "resolve", return_value=lock_deps.Resolution(
                    pins=dict(pins), yanked=set(),
                    gated=dict(pins if gated is None else gated))), \
                    patch.object(lock_deps.subprocess, "run",
                                 side_effect=AssertionError("live pip in drift")), \
                    contextlib.redirect_stdout(out):
                code = lock_deps.drift("python", req, lock)
            return code, out.getvalue()

    def test_changed_pin_reports_suggested_subject(self):
        # bump(): 1.0 -> 1.1 moves the second segment, so the kind is "minor"
        code, out = self.drift(
            {"demo": "1.1", "tzdata": "2026.5"},
            gated={"demo": "1.0", "tzdata": "2026.5"})
        self.assertEqual(code, 1)
        self.assertIn("DRIFT:", out)
        self.assertIn("changed: demo lock=1.0 current=1.1", out)
        self.assertIn("suggested subject: fix: refresh the dependency lock "
                      "(demo 1.0->1.1 minor)", out)

    def test_clean_resolution_passes(self):
        code, out = self.drift({"demo": "1.0", "tzdata": "2026.5"})
        self.assertEqual(code, 0)
        self.assertNotIn("DRIFT:", out)

    def test_carried_tzdata_warns_and_passes(self):
        # the win32-only Django dep: absent from the Linux resolution, kept in
        # the shipped lock as a warning, never a failure
        code, out = self.drift({"django": "6.1.3"}, req_text="django>=5.0\n",
                               lock_text=self.DJANGO_LOCK)
        self.assertEqual(code, 0)
        self.assertIn("warning: extra in lock: tzdata", out)


class AgeGateReplayTests(unittest.TestCase):
    """CLIP-102 replay: httpcore2/httpx2 2.16.1 crossed the 7-day age gate
    between a green local run (08:23 UTC) and a red CI run (08:53 UTC). On a
    fake release index under a fixed clock, `check` keeps one verdict on both
    sides of the crossing; only the non-blocking `drift` report moves."""
    UPLOAD = datetime(2026, 11, 16, 8, 40, tzinfo=timezone.utc)
    # name -> [(version, upload time)]; 2.16.1 is the newest release, so no
    # newer release exists when it crosses the gate
    RELEASES = [("2.16.0", datetime(2026, 10, 1, tzinfo=timezone.utc)), ("2.16.1", UPLOAD)]
    INDEX = {"httpcore2": RELEASES, "httpx2": RELEASES}
    REQ = "httpcore2>=2.16\nhttpx2>=2.16\n"
    LOCK = ("httpcore2==2.16.0 \\\n    --hash=sha256:aaaa\n"
            "httpx2==2.16.0 \\\n    --hash=sha256:bbbb\n")

    def fake_pip(self, cmd, **kwargs):
        """`pip install --dry-run` against INDEX: honors --uploaded-prior-to,
        -c exact pins, and --no-deps installs of the lock's exact pins."""
        if "--no-deps" in cmd:  # check: installs the exact lock pins
            self.assertNotIn("--uploaded-prior-to", cmd)
            pins = lock_deps.read_pins(Path(cmd[cmd.index("-r") + 1]))
        else:
            cutoff = None
            if "--uploaded-prior-to" in cmd:
                cutoff = datetime.strptime(cmd[cmd.index("--uploaded-prior-to") + 1],
                                           "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            held = {}
            if "-c" in cmd:
                for line in Path(cmd[cmd.index("-c") + 1]).read_text(encoding="utf-8").split():
                    n, v = line.split("==")
                    held[n] = v
            pins = {}
            for line in Path(cmd[cmd.index("-r") + 1]).read_text(encoding="utf-8").splitlines():
                n = lock_deps.canon(re.match(r"[A-Za-z0-9_.-]+", line).group())
                ok = [v for v, up in self.INDEX[n] if cutoff is None or up < cutoff]
                pins[n] = held.get(n, ok[-1])
        for n, v in pins.items():
            self.assertIn(v, [v2 for v2, _ in self.INDEX[n]], f"{n}=={v} not on the index")
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"install": [
            {"is_yanked": False, "metadata": {"name": n, "version": v}}
            for n, v in pins.items()]}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def run_at(self, age, command):
        now = self.UPLOAD + age

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        with tempfile.TemporaryDirectory() as d:
            req = Path(d) / "requirements.txt"
            req.write_text(self.REQ, encoding="utf-8")
            lock = Path(d) / "requirements.lock"
            lock.write_text(self.LOCK, encoding="utf-8")
            out = io.StringIO()
            with patch.object(lock_deps, "datetime", FixedClock), \
                    patch.object(lock_deps.subprocess, "run", side_effect=self.fake_pip), \
                    contextlib.redirect_stdout(out):
                code = getattr(lock_deps, command)("python", req, lock)
            return code, out.getvalue()

    BEFORE = timedelta(days=6, hours=23)  # local green run: newest release not yet gated in
    AFTER = timedelta(days=7, hours=1)    # CI run: the same release now past the gate

    def test_check_verdict_does_not_flip_across_the_gate(self):
        before = self.run_at(self.BEFORE, "check")
        after = self.run_at(self.AFTER, "check")
        self.assertEqual(before, (0, "ok: 2 pins cover requirements.txt\n"))
        self.assertEqual(after, before)

    def test_only_drift_reports_the_crossing(self):
        # the clock-dependent comparison lives in the non-blocking drift report
        self.assertEqual(self.run_at(self.BEFORE, "drift")[0], 0)
        code, out = self.run_at(self.AFTER, "drift")
        self.assertEqual(code, 1)
        self.assertIn("changed: httpcore2 lock=2.16.0 current=2.16.1", out)
        self.assertIn("changed: httpx2 lock=2.16.0 current=2.16.1", out)


if __name__ == "__main__":
    unittest.main()
