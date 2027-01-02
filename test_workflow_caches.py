"""Regression: code that runs in a check of main must not get into a release.

A run on main can write the GitHub Actions cache that a tag build reads. So each
release workflow turns every action cache off, and ci.yml installs only with the
lines in CI_INSTALL_LINES.

The checks read the text of a workflow, not the parsed YAML. They ignore quotes
and refuse what they do not know. They do not see a command that a script file or
a shell variable holds.

The checks live in a unittest.TestCase: Django's discovery imports this module,
and an import must run no assertion. scripts/test.sh runs the file standalone.
"""

import os
import re
import unittest

WORKFLOWS = ".github/workflows"
DIRECTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), WORKFLOWS)
# Add a new release workflow here.
RELEASE_WORKFLOWS = ("docker-publish.yml", "android-release.yml", "wait-ci.yml")
# Action -> the input its step must have, because its default can restore a cache.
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
# Each line of ci.yml that installs. A new or a changed line needs a new look.
CI_INSTALL_LINES = {
    "run: sudo apt-get update && sudo apt-get install -y --no-install-recommends ffmpeg",
    "- run: pip install --require-hashes -r requirements.lock",
    "/tmp/clipshelf-tools/bin/pip install --require-hashes -r requirements-tools.lock",
}
INSTALL = (
    r"install|\b(?:npm|npx|pnpm|yarn|bun|bunx|gem|pipx|uvx|poetry)\s+\S"
    r"|\|\s*(?:sudo\s+)?(?:ba)?sh\b"
)
USES = r"(?<![\w-])uses\s*:\s*([^\s@]+)"


def read_workflows():
    texts = {}
    for name in os.listdir(DIRECTORY):
        if name.endswith((".yml", ".yaml")):
            with open(os.path.join(DIRECTORY, name), encoding="utf-8") as f:
                texts[name] = f.read()
    return texts


def code(text):
    """The YAML without comment lines and quotes, with `\\` continuations joined."""
    text = re.sub(r"(?m)^\s*#.*$", "", text)
    return re.sub(r"[\"']", "", re.sub(r"\\\n\s*", " ", text))


def inputs(step):
    """The direct `key: value` lines of the step's `with:` block."""
    step = re.sub(r"(?m)^( *)- ", r"\1  ", step) + "\n"
    block = re.search(r"(?m)^( *)with\s*:\s*\n(?=(\1 +))((?:\1 .*\n| *\n)*)", step)
    return re.findall(rf"(?m)^{block[2]}(\S.*?)(?: +#.*)? *$", block[3]) if block else []


class TestWorkflowCaches(unittest.TestCase):
    longMessage = False  # Do not print the whole file before the message.

    def check_release(self, texts):
        for name in RELEASE_WORKFLOWS:
            path, text, settings = f"{WORKFLOWS}/{name}", code(texts[name]), 0
            # Steps and jobs apart: the `with:` of one must not serve another.
            for step in re.split(r"(?m)^(?=\s*-\s|  \S)", text):
                for action in re.findall(USES, step):
                    if action.startswith("./"):
                        self.assertIn(
                            action.removeprefix(f"./{WORKFLOWS}/"),
                            RELEASE_WORKFLOWS,
                            f"{path}: add {action} to RELEASE_WORKFLOWS",
                        )
                        continue
                    self.assertIn(
                        action,
                        RELEASE_ACTIONS,
                        f"{path}: a new action can restore a cache by default; "
                        f"check {action}, then add it to RELEASE_ACTIONS",
                    )
                    setting = RELEASE_ACTIONS[action]
                    if setting:
                        self.assertIn(
                            setting,
                            inputs(step),
                            f"{path}: {action} needs `{setting}` in its `with:` block",
                        )
                        settings += 1
            self.assertEqual(
                text.lower().count("cache"),
                settings,
                f"{path}: remove each cache that RELEASE_ACTIONS does not ask for",
            )

    def check_ci(self, texts):
        path = f"{WORKFLOWS}/ci.yml"
        text = code(texts["ci.yml"])
        for action in re.findall(USES, text):
            self.assertIn(
                action,
                CI_ACTIONS,
                f"{path}: a new action can install a tool without hashes; "
                f"check {action}, then add it to CI_ACTIONS",
            )
        found = {line.strip() for line in text.splitlines() if re.search(INSTALL, line)}
        self.assertEqual(
            found,
            CI_INSTALL_LINES,
            f"{path}: other install lines: {sorted(found ^ CI_INSTALL_LINES)}; install "
            "from a hash-locked file, then update CI_INSTALL_LINES",
        )

    def test_release_workflows_restore_no_cache(self):
        self.check_release(read_workflows())

    def test_ci_installs_only_hash_locked_tools(self):
        self.check_ci(read_workflows())

    def test_refuses_each_text_that_an_older_check_accepted(self):
        release, ci = self.check_release, self.check_ci
        step = "      - uses: "
        run = "      - run: |\n          "
        next_job = "  call:\n    uses: ./.github/workflows/wait-ci.yml\n    with:\n"
        for check, name, added in (
            # A quoted `cache` key.
            (release, "android-release.yml", step + 'actions/setup-java@v0\n        with:\n          "cache": gradle\n'),
            # The setting under `env`, or under the `with` of the next job.
            (release, "android-release.yml", step + "gradle/actions/setup-gradle@v0\n        env:\n          cache-disabled: true\n"),
            (release, "docker-publish.yml", step + "docker/setup-buildx-action@v0\n" + next_job + "      cache-binary: false\n"),
            # A quoted `uses` key.
            (release, "docker-publish.yml", '      - "uses": actions/setup-node@v0\n'),
            (ci, "ci.yml", '      - "uses": astral-sh/ruff-action@v0\n'),
            # A quoted pip path, a pip option with a value, a `#` in a string.
            (ci, "ci.yml", run + '"/tmp/t/bin/pip" install ruff\n'),
            (ci, "ci.yml", run + "pip --python /usr/bin/python install ruff\n"),
            (ci, "ci.yml", run + 'echo " #" && pip install ruff\n'),
        ):
            with self.subTest(added=added):
                texts = read_workflows()
                texts[name] += added
                with self.assertRaises(AssertionError):
                    check(texts)

    def test_a_pr_check_may_use_the_pip_cache(self):
        pr_check = (
            "on: pull_request\njobs:\n  check:\n    steps:\n"
            "      - uses: actions/setup-python@v0\n        with:\n          cache: pip\n"
        )
        self.check_release({**read_workflows(), "pr-check.yml": pr_check})


if __name__ == "__main__":
    unittest.main()
