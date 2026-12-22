"""Regression: the pip-audit gate may ignore CVE-2026-137940 only while no
clipshelf code touches PIL.ImageMath, and the ignore must go away with it.

CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9, pillow 13.0.0): ImageMath's integer
divide and modulo trap on INT32_MIN / -1 (src/_imagingmath.c). Pillow shipped
no fixed release when the ignore went in (2026-12-22: PyPI's newest 13.x is
still 13.0.0), so the ci.yml audit step carries --ignore-vuln until one
exists. That ignore is only safe while clipshelf never imports or calls
ImageMath; this file pins both halves of that bargain.
"""
import io
import os
import re
import tokenize

ROOT = os.path.dirname(os.path.abspath(__file__))
CVE = "CVE-2026-137940"
FLAG = f"--ignore-vuln {CVE}"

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
ci = open(os.path.join(ROOT, ".github/workflows/ci.yml"), encoding="utf-8").read()
audit = [l for l in ci.splitlines()
         if l.strip().startswith("- run: pip-audit")]
assert len(audit) == 1, "ci.yml must keep exactly one pip-audit step"
flagged = FLAG in audit[0]
if pin == "13.0.0":
    assert flagged, (
        f"ci.yml must ignore {CVE} while the lock pins pillow {pin}: no fixed "
        "Pillow release exists yet; see the comment on the audit step")
else:
    assert not flagged, (
        f"the lock no longer pins pillow 13.0.0 ({pin}); check whether that "
        f"release fixes {CVE} and remove the --ignore-vuln flag if it does")
print(f"ok: the {CVE} ignore flag matches the pinned pillow {pin}")
