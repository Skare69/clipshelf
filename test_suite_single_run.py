"""Suite-list pins: each check in scripts/test.sh runs exactly once.

CLIP-408: the snippet oracle property was invoked twice in the suite —
once through Django discovery and once by a labeled verbosity-2 line —
so one suite run executed 300 random cases against the card's budget of
about 150. The list now names every Django test through discovery's
verbosity 2 with a single `clipshelf.py test` invocation, and this pin
keeps the whole list single-run: a second invocation line, or a silent
verbosity-1 suite, fails here before the suite wastes a run.
"""
import pathlib
import re
import sys

TEST_SH = pathlib.Path(__file__).parent / "scripts" / "test.sh"


def main():
    lines = TEST_SH.read_text(encoding="utf-8").splitlines()
    invocations = [
        line for line in lines
        if re.search(r"\bclipshelf\.py test\b", line)
        and not line.lstrip().startswith("#")
    ]
    problems = []
    if len(invocations) != 1:
        problems.append(
            f"expected exactly one 'clipshelf.py test' invocation, "
            f"found {len(invocations)}")
    else:
        if "--verbosity 2" not in invocations[0]:
            problems.append(
                "the Django suite invocation must carry --verbosity 2, "
                "so the suite output names each test")
        if "test_library.EntryApiTests" in invocations[0]:
            problems.append(
                "the snippet oracle property must run through discovery "
                "only, never a second labeled invocation")
    for problem in problems:
        print(f"FAIL {problem}")
    if problems:
        return 1
    print("ok: scripts/test.sh runs the Django suite once, at verbosity 2")
    return 0


if __name__ == "__main__":
    sys.exit(main())
