"""Regression: code that runs in a check of main must not get into a release.

A run on main can write the GitHub Actions cache that a tag build reads. So the
release workflows restore no cache, and ci.yml installs its Python tools only
from hash-locked files, with no other installer.

The checks live in a unittest.TestCase: Django's discovery imports this module,
and an import must run no assertion. scripts/test.sh runs the file standalone.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
WORKFLOWS = ".github/workflows"
# Every other workflow gets the release rules, so a new one gets them too.
CHECKS = {"ci.yml", "lock-drift.yml", "pr-title.yml"}
# Action -> the cache setting its step must carry. Its default can restore one.
RELEASE_ACTIONS = {
    "actions/checkout": None,
    "actions/upload-artifact": None,
    "actions/download-artifact": None,
    "actions/setup-java": None,
    "docker/login-action": None,
    "docker/build-push-action": None,
    "docker/setup-buildx-action": "cache-binary: false",
    "docker/setup-qemu-action": "cache-image: false",
    "gradle/actions/setup-gradle": "cache-disabled: true",
}
CI_ACTIONS = {
    "actions/checkout",
    "actions/setup-python",
    "actions/setup-node",
    "actions/setup-java",
    "actions/upload-artifact",
    "docker/setup-buildx-action",
    "docker/build-push-action",
    "gradle/actions/setup-gradle",
}
USES = r"""(?<![\w-])uses:\s*["']?([^\s"'@]+)"""
INSTALLERS = (
    r"\b(?:pipx|uvx|npx)\b|\buv\s+(?:pip|tool)\b"
    r"|\b(?:npm|pnpm|yarn)\s+(?:install|i|add)\b|\b(?:gem|cargo|go)\s+install\b"
    # The "|" after "key: " opens a YAML block; it is not a pipe.
    r"|(?<!:[ \t])(?<!\|)\|\s*(?:sudo\s+)?(?:ba)?sh\b"
)
PIP_INSTALL = r"\bpip3?(?:\.\d+)?\s+(?:-\S+\s+)*install\b([^\n;&|]*)"


def code(rel):
    """The file without comments, with `\\` continuation lines joined."""
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        text = re.sub(r"(?m)(?:^|(?<=\s))#.*$", "", f.read())
    return re.sub(r"\\\n\s*", " ", text)


class TestWorkflowCaches(unittest.TestCase):
    longMessage = False  # Do not print the whole file before the message.

    def test_release_workflows_restore_no_cache(self):
        names = {
            name
            for name in os.listdir(os.path.join(ROOT, WORKFLOWS))
            if name.endswith((".yml", ".yaml"))
        } - CHECKS
        for name in ("docker-publish.yml", "android-release.yml", "wait-ci.yml"):
            self.assertIn(name, names, f"{WORKFLOWS}/{name}: missing; restore it")
        for name in sorted(names):
            path = f"{WORKFLOWS}/{name}"
            text = code(path)
            for needle in ("cache-from", "cache-to", "type=gha", "actions/cache"):
                self.assertNotIn(
                    needle, text, f"{path}: `{needle}` uses the Actions cache; remove it"
                )
            for step in re.split(r"(?m)^(?=\s*-\s)", text):
                required = []
                for action in re.findall(USES, step):
                    local = action.removeprefix(f"./{WORKFLOWS}/")
                    if local != action:
                        self.assertIn(
                            local,
                            names,
                            f"{path}: {action} is not checked as a release "
                            "workflow; do not call a check workflow",
                        )
                        continue
                    self.assertIn(
                        action,
                        RELEASE_ACTIONS,
                        f"{path}: a new action can restore a cache by default; "
                        f"check {action}, then add it to RELEASE_ACTIONS",
                    )
                    if RELEASE_ACTIONS[action]:
                        required.append(RELEASE_ACTIONS[action])
                found = [
                    line.strip()
                    for line in re.findall(r"(?<![\w.-])cache[\w-]*\s*:[^,}\n]*", step)
                ]
                self.assertEqual(
                    found,
                    required,
                    f"{path}: wrong cache settings in the step `{step.strip()[:80]}`; "
                    f"found {found}, must be exactly {required}",
                )

    def test_ci_installs_only_hash_locked_tools(self):
        path = f"{WORKFLOWS}/ci.yml"
        text = code(path)
        for action in re.findall(USES, text):
            self.assertIn(
                action,
                CI_ACTIONS,
                f"{path}: a new action can install a tool without hashes; "
                f"check {action}, then add it to CI_ACTIONS",
            )
        self.assertNotIn(
            "pip-install:", text, f"{path}: `pip-install:` has no hash check; remove it"
        )
        installer = re.search(INSTALLERS, text)
        self.assertIsNone(
            installer,
            f"{path}: `{installer and installer[0]}` installs code without a hash "
            "check; use `pip install --require-hashes -r <lock file>`",
        )
        locks = set()
        for args in re.findall(PIP_INSTALL, text):
            fix = (
                f"{path}: `pip install{args}` must have --require-hashes and -r "
                "<lock file>, and must name no package"
            )
            self.assertIn("--require-hashes", args.split(), fix)
            files = re.findall(r"(?:-r|--requirement)[\s=]+(\S+)", args)
            self.assertEqual(
                [word for word in args.split() if not word.startswith("-")], files, fix
            )
            locks.update(files)
        for lock in ("requirements.lock", "requirements-tools.lock"):
            self.assertIn(lock, locks, f"{path}: install {lock} with --require-hashes")
        for lock in sorted(locks):
            self.assertTrue(
                os.path.isfile(os.path.join(ROOT, lock)),
                f"{lock}: missing; make it with scripts/lock_deps.py",
            )
            for line in code(lock).splitlines():
                if line.strip():
                    self.assertIn(
                        "--hash=",
                        line,
                        f"{lock}: `{line}` has no hash; make the lock again",
                    )
        for tool in ("ruff", "pip-audit"):
            self.assertRegex(
                code("requirements-tools.lock"),
                rf"(?m)^{tool}==",
                f"requirements-tools.lock: no pin for {tool}; add it to "
                "requirements-tools.txt and make the lock again",
            )


if __name__ == "__main__":
    unittest.main()
