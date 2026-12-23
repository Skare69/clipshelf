"""Regression: the pip-audit gate may ignore CVE-2026-137940 only while no
clipshelf code touches PIL.ImageMath, every documented copy of the audit
command stays in step with the pinned version, and the suite never gates on
state outside this repository.

CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, pillow 13.0.0): ImageMath's integer
divide and modulo trap on INT32_MIN / -1 (src/_imagingmath.c). Pillow shipped
no fixed release when the ignore went in (2026-12-22: PyPI's newest 13.x is
still 13.0.0), so the audit step carries --ignore-vuln until one exists.

The checks live in a unittest.TestCase: Django's discovery imports every test
module it finds, and an import must run no assertion (CLIP-302: import-time
statements failed `clipshelf.py test` whenever the tree's surroundings
differed from CI's clean clone). scripts/test.sh also runs this file
standalone; unittest.main() keeps that path and its exit code.
"""
import io
import os
import re
import subprocess
import tokenize
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
CVE = "CVE-2026-137940"
FLAG = f"--ignore-vuln {CVE}"
VULNERABLE_PIN = "13.0.0"
CMD = re.compile(r"\bpip[-_]audit\b")
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".worktrees",
             "data", "cache", "build"}
SKIP_SUFFIXES = (".pyc", ".png", ".jpg", ".webp", ".apk")

# Half 4 pins the boundary: no file the suite reads may name the provisioning
# source or its host path. The needles are split so this scan does not trip
# on its own source.
NEEDLES = ("agent-" + "data", "AGENT" + "_DATA", "/work" + "space")


def pillow_pin():
    """Half 2: the ignore flag and the vulnerable pin stand or fall together.
    While the lock pins pillow 13.0.0 the flag must be present; the moment
    the lock moves, the flag must be gone, so a fixed release can never sit
    ignored."""
    with open(os.path.join(ROOT, "requirements.lock"), encoding="utf-8") as f:
        lock = f.read()
    pin = re.search(r"^pillow==([^\s\\]+)", lock, re.M)
    assert pin, "requirements.lock must pin pillow"
    return pin.group(1)


def repo_files():
    """The file set the repo-wide scans read: the git-tracked files when ROOT
    is a git work tree, else every file below ROOT (the mutation harness
    copies exactly the tracked files into a plain directory, so there the
    walk sees the same set). A bare `git ls-files` call broke the whole suite
    outside a checkout, and a plain walk that read untracked files gated the
    committed suite on untracked local state such as the provisioned copy of
    AGENTS.md (CLIP-302)."""
    try:
        proc = subprocess.run(["git", "-C", ROOT, "ls-files", "-z"],
                              capture_output=True)
    except OSError:  # no git binary: a bare copy of the tracked files
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip(b"\0"):
        return sorted(line for line in proc.stdout.decode("utf-8").split("\0")
                      if line)
    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if not name.endswith(SKIP_SUFFIXES):
                rel = os.path.relpath(os.path.join(dirpath, name), ROOT)
                files.append(rel.replace(os.sep, "/"))
    return sorted(files)


class TestNoImageMath(unittest.TestCase):
    def test_half1_clipshelf_never_uses_imagemath(self):
        # Half 1: clipshelf must not use ImageMath. Scan NAME tokens, not raw
        # text, so prose in comments or docstrings never trips the guard while
        # any real use (from PIL import ImageMath, PIL.ImageMath.eval, a bare
        # reference) does.
        pkg = os.path.join(ROOT, "clipshelf")
        for dirpath, _, filenames in os.walk(pkg):
            for name in sorted(filenames):
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                    assert tok.type != tokenize.NAME or tok.string != "ImageMath", (
                        f"{os.path.relpath(path, ROOT)}:{tok.start[0]}: clipshelf must "
                        f"not use ImageMath; the pip-audit ignore for {CVE} covers "
                        "exactly this gap, so an import breaks the ignore's premise")
        print(f"ok: no clipshelf code uses ImageMath (the {CVE} ignore stays narrow)")

    def test_half2_requirements_lock_pins_pillow(self):
        print(f"ok: requirements.lock pins pillow {pillow_pin()}")

    def test_half3_documented_audit_commands_match_the_pin(self):
        # Half 3: every documented copy of the audit command obeys the same
        # bargain. A doc command that exits 1 while CI is green is the drift
        # this file exists to prevent (CLIP-284 send-back 1: CONTRIBUTING.md
        # and research/ kept the pre-ignore command). The command must sit on
        # one line so this scan can see its flag. Only tracked files count:
        # reading untracked state (the provisioned AGENTS.md, kept out of the
        # repo by operator choice) gated the committed suite on another host's
        # staleness (CLIP-302).
        pin = pillow_pin()
        commands = []
        for rel in repo_files():
            if rel.endswith(SKIP_SUFFIXES):
                continue
            path = os.path.join(ROOT, rel)
            with open(path, encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, 1):
                    if CMD.search(line) and "-r requirements.lock" in line:
                        commands.append((rel, lineno, line.rstrip()))
        assert commands, "the scan must still find the repo's pip-audit commands"
        seen = {p for p, _, _ in commands}
        for must in (".github/workflows/ci.yml", "CONTRIBUTING.md"):
            assert any(p == must for p in seen), f"the scan lost {must}"
        for path, lineno, line in commands:
            if pin == VULNERABLE_PIN:
                assert FLAG in line, (
                    f"{path}:{lineno}: a documented audit command exits 1 while the "
                    f"lock pins pillow {pin}; add {FLAG} on that same line, in step "
                    "with the comment on the ci.yml audit step")
            else:
                assert FLAG not in line, (
                    f"{path}:{lineno}: the lock no longer pins pillow "
                    f"{VULNERABLE_PIN} ({pin}); re-check the CVE and drop {FLAG} "
                    "here too")
        print(f"ok: {len(commands)} documented audit commands match the pinned "
              f"pillow {pin}")

    def test_half4_the_suite_reads_only_repository_state(self):
        # Half 4: the suite must never gate on state outside this repository.
        # The provisioning source of AGENTS.md lives in another repo on
        # another host; a guard that read it made the committed suite fail
        # wherever that source was readable and stale (CLIP-284 send-back 2).
        # Byte-equality of a provisioned copy is the provisioning system's own
        # invariant, enforced where the source lives. Pin the boundary instead:
        # no tracked file may name the provisioning source or its host path.
        files = repo_files()
        hits = []
        for rel in files:
            with open(os.path.join(ROOT, rel), encoding="utf-8",
                      errors="replace") as f:
                text = f.read()
            for needle in NEEDLES:
                if needle in text:
                    hits.append(f"{rel} ({needle!r})")
        assert not hits, (
            "tracked files must not name the provisioning source or host paths; "
            "the suite reads only repository state, and provisioning parity is "
            "enforced where the source lives: " + ", ".join(hits))
        print(f"ok: {len(files)} tracked files stay inside the repository boundary")


if __name__ == "__main__":
    unittest.main()
