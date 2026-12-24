"""Regression: docker-publish must derive every image tag from the validated
version, never from the raw GITHUB_REF_NAME (v0.11.0 release-review finding),
and a release must get exactly latest, vX.Y.Z and X.Y.Z (CLIP-47: the X.Y tag
is dropped, and latest ships only on a v* tag push, as Ottr and Velvarr do).
The latest gate is the push event, not GITHUB_REF_TYPE: a workflow_dispatch
started from a tag ref also has GITHUB_REF_TYPE=tag and must not move latest.

On workflow_dispatch GITHUB_REF_NAME is the starting branch, so publishing it
raw produced a mutable branch tag from main, an invalid image reference from
`ott/<task-id>-<slug>` branches, and let any branch named `latest` overwrite
that tag. Simulates the build job's resolve steps (image name lowercasing,
version validation) and the publish job's "Resolve versioned tags" step in
bash with the same env the runner provides and asserts the emitted tags.

CLIP-263: the image is built exactly once and pushed untagged — addressable
only by its digest. The verify matrix pulls that digest (amd64 natively, arm64
under QEMU) and publish attaches the release tags to that exact digest. The
structural asserts below pin that wiring.

CLIP-353: the push goes through the outputs form (push-by-digest), not a bare
"push: true". buildx refuses to push without a tag ("tag is needed when
pushing to registry", run 51588304937 for v0.14.0). ci.yml's
docker-untagged-push job mirrors the build step's form against a local
registry service on every push. The parity asserts below compare the two
places, so the mirror cannot drift from the real step.
"""
import http.server
import os
import re
import subprocess
import tempfile
import threading

WORKFLOW = os.path.join(os.path.dirname(__file__), ".github/workflows/docker-publish.yml")
# ${{ github.repository }} with mixed case, to also prove the lowercasing.
IMAGE = "ghcr.io/skare69/clipshelf"
# Distribution-reference-shaped tag components only: v-prefixed semver, full
# semver, or the release flavor tag latest. A branch name (with or without a
# slash) never matches.
TAG_RE = re.compile(r"(v?\d+\.\d+\.\d+|\d+\.\d+|latest)")


def step_script(name, path=WORKFLOW):
    lines = open(path).read().splitlines()
    start = next(i for i, l in enumerate(lines) if name in l)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body)


def run_step(script, env_extra):
    with tempfile.TemporaryDirectory() as tmp:
        output = os.path.join(tmp, "github_output")
        env = dict(os.environ, GITHUB_OUTPUT=output, **env_extra)
        subprocess.run(["bash", "-c", script], env=env, check=True,
                       capture_output=True, text=True)
        return open(output).read()


def build_and_tag(event_name, ref_type, ref, version_input):
    """Simulate the build job's resolve steps, then publish's tag step."""
    # The image-name step receives github.repository in mixed case and must
    # lowercase it.
    image_out = run_step(
        step_script("name: Resolve image name").replace(
            "${{ github.repository }}", "Skare69/Clipshelf"),
        {})
    image = next(l for l in image_out.splitlines()
                 if l.startswith("image=")).split("=", 1)[1]
    assert image == IMAGE, (image, "lowercasing lost")
    version_out = run_step(step_script("name: Resolve version"), dict(
        GITHUB_EVENT_NAME=event_name, GITHUB_REF_TYPE=ref_type,
        GITHUB_REF_NAME=ref, VERSION_INPUT=version_input))
    version = next(l for l in version_out.splitlines()
                   if l.startswith("version=")).split("=", 1)[1]
    tags_out = run_step(step_script("name: Resolve versioned tags"), dict(
        EVENT=event_name, IMAGE=image, VERSION=version))
    return tags_out.split("tags<<TAGS\n", 1)[1].split("\nTAGS", 1)[0].splitlines()


def check(name, event_name, ref_type, ref, version_input, expected):
    tags = build_and_tag(event_name, ref_type, ref, version_input)
    for tag in tags:
        assert tag.startswith(IMAGE + ":"), (name, "not the test image", tag)
        assert TAG_RE.fullmatch(tag.split(":", 1)[1]), (name, "invalid reference", tag)
    expected_tags = [f"{IMAGE}:{t}" for t in expected]
    assert tags == expected_tags, (name, tags, expected_tags)
    print(f"ok: {name}: {' '.join(tags)}")


def check_refused(name, event_name, ref_type, ref, version_input):
    try:
        build_and_tag(event_name, ref_type, ref, version_input)
    except subprocess.CalledProcessError:
        print(f"ok: {name}: invalid version refused")
        return
    raise AssertionError((name, "invalid version accepted"))


# The acceptance cases: dispatch from main, and a v* tag push.
check("dispatch from main", "workflow_dispatch", "branch", "main", "0.11.1",
      ["v0.11.1", "0.11.1"])
check("tag push", "push", "tag", "v0.11.0", "", ["latest", "v0.11.0", "0.11.0"])
# Branch shapes that made the raw GITHUB_REF_NAME invalid or hostile.
check("dispatch from task branch", "workflow_dispatch", "branch",
      "ott/1a2b3c4d-fix-thing", "0.11.1", ["v0.11.1", "0.11.1"])
check("branch named like a tag", "workflow_dispatch", "branch", "latest",
      "0.10.0", ["v0.10.0", "0.10.0"])
# A dispatch started from a tag ref: GITHUB_REF_TYPE is tag, but the event is
# workflow_dispatch, so this manual rerun of an older version must not move
# latest (send-back 1 of 4 on CLIP-47).
check("dispatch from a tag ref", "workflow_dispatch", "tag", "v0.10.0",
      "0.10.0", ["v0.10.0", "0.10.0"])
# The version step must refuse anything that is not three numeric components:
# a dispatch without an explicit version input falls back to GITHUB_REF_NAME,
# which is the branch name (CLIP-263 moved this validation into the build job,
# the refusal itself predates it).
check_refused("dispatch from task branch without version input",
              "workflow_dispatch", "branch", "ott/1a2b3c4d-fix-thing", "")
check_refused("garbage version input", "workflow_dispatch", "branch",
              "main", "abc")
print("ok: every publish tag derives from the validated version; latest ships only on a v* tag push")

# CLIP-263 structural pin: the release tags can only serve the digest the
# verify matrix checked. CLIP-353: the push goes through the outputs form,
# because a bare "push: true" with no tag cannot push at all.
text = open(WORKFLOW).read()
assert text.count("docker/build-push-action") == 1, "the image must be built exactly once"
build_with = text.split("docker/build-push-action", 1)[1].split("\n      - ", 1)[0]
# Comment lines are prose, not build inputs; the pin must not trip on them.
build_with = "\n".join(l for l in build_with.splitlines() if not l.lstrip().startswith("#"))
assert "push: true" not in build_with, \
    "a bare push: true with no tag fails in buildx (CLIP-353)"
assert "push-by-digest=true" in build_with and "push=true" in build_with, \
    "the pushed build must export by digest (CLIP-353)"
assert "\n          tags:" not in build_with, \
    "the pushed build must not carry tags (digest-only push)"
assert "digest: ${{ steps.image.outputs.digest }}" in text, \
    "the build job must expose the pushed digest"
assert "needs: [build]" in text and "needs: [build, verify]" in text, \
    "publish must gate on the build and every verify leg"
assert text.count("DIGEST: ${{ needs.build.outputs.digest }}") == 2, \
    "verify and publish must both reference needs.build.outputs.digest"
assert 'docker pull --platform "$PLATFORM" "$IMAGE@$DIGEST"' in text, \
    "verify must pull the pushed digest"
assert "platform: linux/arm64" in text, "arm64 needs a verify leg"
assert "docker/setup-qemu-action" in text, "the arm64 verify leg needs QEMU"
assert 'docker buildx imagetools create "${args[@]}" "$IMAGE@$DIGEST"' in text, \
    "publish must tag the verified digest"
assert "published tag does not reference the verified platform images" in text, \
    "publish must assert the tagged children match the verified digests"
assert text.count("IMAGE_VERSION=") == 1, \
    "the single (verified) build carries the version build args"
print("ok: publish tags only the digest the verify matrix checked")

# CLIP-353 parity pin: ci.yml's docker-untagged-push job runs the same
# build-push-action pin, the same outputs form, and publish's single-source
# imagetools create against a local registry. The two places cannot share one
# source, so this test compares them: drift fails CI on every push, long
# before a tag exists.
CI_WORKFLOW = os.path.join(os.path.dirname(__file__), ".github/workflows/ci.yml")
ci_text = open(CI_WORKFLOW).read()
PUSH_PIN = "docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc"  # v7.4.0
assert text.count(PUSH_PIN) == 1 and ci_text.count(PUSH_PIN) == 1, \
    "the untagged push and its mirror must use the same pinned build-push-action"

UNTAGGED_OUTPUTS = ("outputs: type=image,name=${{ steps.env.outputs.image }},"
                    "push-by-digest=true,name-canonical=true,push=true")


def outputs_form(source, where):
    """The outputs line of the first build-push-action with-block."""
    seg = source.split("docker/build-push-action@", 1)[1]
    line = next((l.strip() for l in seg.splitlines()
                 if l.strip().startswith("outputs: ")), None)
    assert line, f"{where}: the build step must push through the outputs form"
    return line


dp_form = outputs_form(text, "docker-publish.yml")
ci_form = outputs_form(ci_text, "ci.yml")
assert dp_form == UNTAGGED_OUTPUTS, \
    (dp_form, "docker-publish push form drifted from the verified form")
assert ci_form == dp_form, \
    (ci_form, "ci.yml must run docker-publish's exact push form")
assert ".github/fixtures/untagged-push" in ci_text, \
    "the mirror must build the scratch fixture (two platforms, no QEMU)"
assert ci_text.count("docker buildx imagetools create") == 1, \
    "the mirror must run exactly one imagetools create"
ci_create = next(l.strip() for l in ci_text.splitlines()
                 if l.strip().startswith("run: docker buildx imagetools create"))
assert ci_create.count("-t ") == 1 and ci_create.count("@$DIGEST") == 1, \
    "the mirror must tag the pushed digest from exactly one source"
print("ok: ci.yml mirrors the untagged push form and the single-source imagetools create")

# CLIP-353 merge-push regression (CI run 51635226614): registry:2 (2.8.3)
# answers 404 NAME_UNKNOWN for tags/list on a repository that only holds
# digest-addressed manifests — tagstore.All maps the missing tags path to
# ErrRepositoryUnknown and the handler reports NAME_UNKNOWN. After a
# push-by-digest push that 404 means "no tags", not "missing repository".
# The untagged check must prove the pushed digest exists, accept 200 with an
# empty or null tag list and the tag-less 404, and fail on any tag, on a lost
# digest, or on any other registry answer.


class TagsServer:
    """One canned tags/list answer per instance, on an ephemeral port."""

    def __init__(self, status, body):
        payload = body.encode()

        class handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.port

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        return False


def run_ci_step(env_extra, status, body, inspect_exit=0):
    script = step_script("The untagged push left no tag in the registry", CI_WORKFLOW)
    with TagsServer(status, body) as port, tempfile.TemporaryDirectory() as stub_dir:
        stub = os.path.join(stub_dir, "docker")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\nexit " + str(inspect_exit) + "\n")
        os.chmod(stub, 0o755)
        script = script.replace("http://localhost:5000", f"http://127.0.0.1:{port}")
        env = dict(os.environ, PATH=stub_dir + os.pathsep + os.environ["PATH"], **env_extra)
        # The runner executes step scripts with `bash -e` (visible in the CI
        # log); the simulation must match or failures do not reproduce.
        return subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True,
                              text=True, timeout=60)


CHECK_ENV = {"IMAGE": "localhost:5000/clipshelf-untagged-check",
             "DIGEST": "sha256:" + "a" * 64}
OK_LINE = "ok: the registry holds only the untagged manifests"

# The tag-less listings a successful untagged push must accept: an empty or
# null tag list (registry:3 shape) and the 404 NAME_UNKNOWN of registry 2.8.x.
for status, body in (
        (200, '{"name":"clipshelf-untagged-check","tags":[]}'),
        (200, '{"name":"clipshelf-untagged-check","tags":null}'),
        (404, '{"errors":[{"code":"NAME_UNKNOWN","message":"repository name not known to registry"}]}')):
    proc = run_ci_step(CHECK_ENV, status, body)
    assert proc.returncode == 0, (status, proc.returncode, proc.stdout, proc.stderr)
    assert OK_LINE in proc.stdout, (status, proc.stdout)

# A tag in the registry must fail the check.
proc = run_ci_step(CHECK_ENV, 200, '{"name":"clipshelf-untagged-check","tags":["v1"]}')
assert proc.returncode != 0, proc
assert "::error::the untagged push must leave no tag in the registry" in proc.stdout, proc.stdout

# A digest the registry does not hold must fail before the listing question.
proc = run_ci_step(CHECK_ENV, 200, '{"name":"clipshelf-untagged-check","tags":[]}',
                   inspect_exit=1)
assert proc.returncode != 0, proc
assert "::error::the pushed digest is not in the local registry" in proc.stdout, proc.stdout

# Any other registry answer fails; it must never read as "untagged".
proc = run_ci_step(CHECK_ENV, 500, "storage error")
assert proc.returncode != 0, proc
assert "::error::unexpected registry answer for tags/list: HTTP 500" in proc.stdout, proc.stdout

print("ok: the untagged check proves the digest exists and accepts the tag-less listing")
