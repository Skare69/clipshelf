# Contributing to clipshelf

Issues and pull requests are welcome.

## Before you start

- Look at the open issues. Claim an issue with a comment before you write code.
- A security problem does not go into a public issue. Report it through
  private vulnerability reporting. See [SECURITY.md](SECURITY.md).
- The development guide is [docs/development.md](docs/development.md). It
  explains the code layout, the tests, and the dependency pinning.

## Setup

```
python3.13 -m venv --clear --upgrade-deps .venv
.venv/bin/python -m pip install --require-hashes -r requirements.lock
```

`--clear` resets the venv, so a package from an earlier run cannot fail the
license gate.

## Checks

Run these commands from the repository root, in this order. As in CI, ruff and
pip-audit go into a separate venv (here `.venv-tools`). They install from the
hash-locked `requirements-tools.lock`.

```
.venv/bin/python scripts/lock_deps.py check
.venv/bin/python scripts/lock_deps.py check requirements-tools.txt requirements-tools.lock
.venv/bin/python check_licenses.py
python3.13 -m venv --clear --upgrade-deps .venv-tools
.venv-tools/bin/python -m pip install --require-hashes -r requirements-tools.lock
.venv-tools/bin/ruff check
.venv-tools/bin/pip-audit -r requirements.lock --no-deps --ignore-vuln CVE-2026-137940
CLIPSHELF_DATA_DIR=/tmp/clipshelf-check PY=.venv/bin/python sh scripts/test.sh
```

Every command must exit 0. The audit step ignores CVE-2026-137940 (pillow
13.0.0): no fixed Pillow release exists yet, and clipshelf never imports
ImageMath, so the trap is unreachable. Keep the flag in step with the comment
on the audit step in `.github/workflows/ci.yml`, and drop it when
requirements.txt can pin a fixed release. The test command needs a throwaway
data dir, never `./data` (the app writes its secret key there).

A change to `android/` adds the Android checks. See
[docs/development.md](docs/development.md#tests) for those commands.

## Pull requests

1. Keep one logical change in one pull request.
2. Run all checks before you open the pull request. CI runs the same checks.
3. Write the commit subject in lowercase and in the imperative, for example
   `fix: keep mailed invitation links alive across cooldown resends`.
4. Link the issue in the pull request description.
