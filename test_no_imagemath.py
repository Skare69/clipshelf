"""Regression: the pip-audit gate may ignore CVE-2026-137940 only while no
clipshelf code touches PIL.ImageMath, every documented copy of the audit
command stays in step with the pinned version, and the provisioned AGENTS.md
still matches its agent-data source.

CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, pillow 13.0.0): ImageMath's integer
divide and modulo trap on INT32_MIN / -1 (src/_imagingmath.c). Pillow shipped
no fixed release when the ignore went in (2026-12-22: PyPI's newest 13.x is
still 13.0.0), so the audit step carries --ignore-vuln until one exists.
"""
import hashlib
import io
import os
import re
import tokenize

ROOT = os.path.dirname(os.path.abspath(__file__))
CVE = "CVE-2026-137940"
FLAG = f"--ignore-vuln {CVE}"
VULNERABLE_PIN = "13.0.0"
CMD = re.compile(r"\bpip[-_]audit\b")
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".worktrees",
             "data", "cache", "build"}
SKIP_SUFFIXES = (".pyc", ".png", ".jpg", ".webp", ".apk")

# Half 1: clipshelf must not use ImageMath. Scan NAME tokens, not raw text, so
# prose in comments or docstrings never trips the guard while any real use
# (from PIL import ImageMath, PIL.ImageMath.eval, a bare reference) does.
pkg = os.path.join(ROOT, "clipshelf")
for dirpath, _, filenames in os.walk(pkg):
    for name in sorted(filenames):
        if not name.endswith(".py"):
            continue
        path = os.path.join(dirpath, name)
        text = open(path, encoding="utf-8").read()
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            assert tok.type != tokenize.NAME or tok.string != "ImageMath", (
                f"{os.path.relpath(path, ROOT)}:{tok.start[0]}: clipshelf must "
                f"not use ImageMath; the pip-audit ignore for {CVE} covers "
                "exactly this gap, so an import breaks the ignore's premise")
print(f"ok: no clipshelf code uses ImageMath (the {CVE} ignore stays narrow)")

# Half 2: the ignore flag and the vulnerable pin stand or fall together. While
# the lock pins pillow 13.0.0 the flag must be present; the moment the lock
# moves, the flag must be gone, so a fixed release can never sit ignored.
lock = open(os.path.join(ROOT, "requirements.lock"), encoding="utf-8").read()
pin = re.search(r"^pillow==([^\s\\]+)", lock, re.M)
assert pin, "requirements.lock must pin pillow"
pin = pin.group(1)

# Half 3: every documented copy of the audit command obeys the same bargain.
# A doc command that exits 1 while CI is green is the drift this file exists
# to prevent (CLIP-284 send-back 1: CONTRIBUTING.md and research/ kept the
# pre-ignore command). The command must sit on one line so this scan can see
# its flag.
commands = []
for dirpath, dirnames, filenames in os.walk(ROOT):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
    for name in sorted(filenames):
        if name.endswith(SKIP_SUFFIXES):
            continue
        path = os.path.join(dirpath, name)
        for lineno, line in enumerate(
                open(path, encoding="utf-8", errors="replace"), 1):
            if CMD.search(line) and "-r requirements.lock" in line:
                commands.append((os.path.relpath(path, ROOT), lineno,
                                 line.rstrip()))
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

# Half 4: AGENTS.md is provisioned from the agent-data repo. When the source
# is reachable, the two copies must stay byte-identical, so a sync can never
# quietly drop the Verified-block edits of a card (send-back 1, blocker 2).
local = os.path.join(ROOT, "AGENTS.md")
source = os.path.join(os.environ.get("AGENT_DATA", "/workspace/agent-data"),
                      "projects", "clipshelf", "AGENTS.md")
if os.path.isfile(local) and os.access(source, os.R_OK):
    got = hashlib.sha256(open(local, "rb").read()).hexdigest()
    want = hashlib.sha256(open(source, "rb").read()).hexdigest()
    assert got == want, (
        "AGENTS.md is provisioned from agent-data; apply the same change to "
        f"the source {source} in the same turn (byte-for-byte, sync commit) "
        "and re-provision; the worktree copy and the source differ")
    print("ok: AGENTS.md matches its agent-data source")
else:
    print("ok: agent-data source not reachable here; the sha check runs "
          "where /workspace/agent-data exists (or point AGENT_DATA at it)")
