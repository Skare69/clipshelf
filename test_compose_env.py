"""Self-check: python test_compose_env.py — every variable the operator's
env example documents must reach the containers through compose.yaml.
CLIP-361: CLIPSHELF_MAX_IMPORT_STAGING_BYTES and CLIPSHELF_IMPORT_BUDGET_BYTES
were documented (deploy/clipshelf.env.example, docs/configuration.md,
docs/operations.md) but never passed, so a Docker deployment silently kept
the code defaults no matter what the operator's .env set."""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))

# NAME= tokens in deploy/clipshelf.env.example: the documented variables,
# live or commented out. Prose mentions without "=" never match.
DOCUMENTED = re.compile(r"(?:^|\s)([A-Z][A-Z0-9_]+)=")

# ${NAME...} interpolations in compose.yaml: every variable the deployment
# passes through the shared environment block (`NAME: ${NAME:-...}`) or
# consumes directly (image, user, volume, port, admin email). A hardcoded
# value fails this pin too, because a changed .env would then have no
# effect on the container.
PASSED = re.compile(r"\$\{([A-Z][A-Z0-9_]+)")


def names(path, pattern, comments):
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    if not comments:
        # Comment lines are prose, not deployment inputs: a commented-out
        # ${NAME} never reaches the containers, so it must not count as a
        # pass-through.
        lines = [ln for ln in lines if not ln.lstrip().startswith("#")]
    return set(pattern.findall("\n".join(lines)))


documented = names(os.path.join(HERE, "deploy", "clipshelf.env.example"),
                   DOCUMENTED, comments=True)
passed = names(os.path.join(HERE, "compose.yaml"), PASSED, comments=False)

missing = sorted(documented - passed)
assert not missing, (
    "deploy/clipshelf.env.example documents variables compose.yaml never "
    f"passes to the containers: {', '.join(missing)}")
extra = sorted(passed - documented)
assert not extra, (
    "compose.yaml interpolates variables deploy/clipshelf.env.example does "
    f"not document: {', '.join(extra)}")
print("ok: compose.yaml passes every variable the env example documents")
