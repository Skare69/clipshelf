# Development

This file describes how to run the app locally for development, the code
layout, the tests, and the dependency pinning rules.

## Run it locally

```
python3.13 -m venv .venv && .venv/bin/python -m pip install --require-hashes -r requirements.lock
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=./data .venv/bin/python clipshelf.py serve 127.0.0.1:8000   # shell 1
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=./data .venv/bin/python clipshelf.py worker                 # shell 2
```

The first-start details (setup wizard, admin recovery, mail) are in [install.md](install.md#run-it-locally).

For UI work without a real library, seed an empty data dir with demo data:

```
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=/tmp/clipshelf-demo .venv/bin/python clipshelf.py seed_demo
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=/tmp/clipshelf-demo .venv/bin/python clipshelf.py serve 127.0.0.1:8000
```

`seed_demo` adds an admin (`demo@example.com`) and a member (`member@example.com`) with
one random password that it prints. It also adds about a dozen filed links and prompts, a shared
"Team picks" collection, a follow, and one inbox job in each state. The command stops
when `CLIPSHELF_DEBUG` is off or when the data dir already has users. Do not start the worker
on demo data: it fetches the queued demo jobs and lists the demo follow.

To see the "new version available" notice, start `serve` as an older release:
add `CLIPSHELF_VERSION=0.13.0` to the `serve` command. The release check runs by default.
The first page load starts the check against the latest GitHub release, and the next load shows
the notice with a link to that release. The check needs network access to `api.github.com`.

## Layout

The product is four pieces:

| Piece | What it does |
|---|---|
| Django app (`clipshelf/`) | accounts, collections, capture receipts, library/search, source viewing, admin |
| Worker (`clipshelf.py worker`) | acquisition (pages, TikTok video/carousels), interpretation, retries |
| Android app (`android/`) | share-sheet capture with a durable outbox, background delivery, online browsing |
| Container (`Dockerfile`, `compose.yaml`) | one image, web + worker roles, SQLite and retained media on one data volume |

The source paths:

| path | what |
|---|---|
| `clipshelf/models.py`, `services.py` | collections, captures, jobs, entries/contributions, assets |
| `clipshelf/views.py`, `urls.py` | JSON API and app shell |
| `clipshelf/accounts.py`, `admin_views.py`, `api.py` | invitation admission, native sessions, the shared JSON envelope, admin endpoints |
| `clipshelf/network.py`, `acquisition.py`, `interpretation.py` | bounded fetching, extractors, model calls |
| `clipshelf/imports.py` | import engine and findings merge |
| `clipshelf/worker.py`, `management/commands/` | job coordinator and operator commands |
| `clipshelf/templates/`, `static/` | web UI |
| `android/` | native client |
| `research/` | the plan and the research behind it |

## Tests

Tests: `sh scripts/test.sh` is the one test list, and CI runs the same file.
It runs after the install, license, lint and audit gates, with `PY` set to an
interpreter that has `requirements.lock` installed (the local setup above uses
`.venv/bin/python`). Run it with a throwaway data dir, never `./data` (the
app writes its secret key there):
`CLIPSHELF_DATA_DIR=/tmp/clipshelf-test PY=.venv/bin/python sh scripts/test.sh`.
It covers the offline Python suites, including the seeded fuzz of the
trust-boundary parsers in `test_properties.py` (150 runs per property, no new
dependencies), the JS regression checks, and the mutation harness self-check
(`mutate.py self-check`); CI uses Node 24. The android job builds the debug
APK, runs `check_licenses.py android` on it, then
`./gradlew :app:testDebugUnitTest` and `./gradlew :app:lintDebug`. A lint
warning fails the build.

Android unit tests use
`$XDG_CACHE_HOME/clipshelf/robolectric-all/<joined versions>` when
`XDG_CACHE_HOME` names an existing writable directory. The path joins both
artifact versions with `_`. All other cases use `android/app/build/robolectric-all`.
A complete cache avoids a new Maven fetch for the pinned jars. Worker and server
cache volumes require separate initial seeds.

## Mutation testing

`python mutate.py` checks that the tests actually pin the domain logic: it
generates single-site mutants (operator swaps, constant tweaks) of the target
modules and runs the normal offline test suite once per mutant. A mutant the
suite still passes is a survived mutant — a behavior no test guards.

- Stdlib only (Python 3.13, `ast` + `unittest`), no new dependencies; the
  mutation tool never ships in the runtime image.
- Safety: mutants run in a workspace under `TEMP/clipshelf-mutation/` that
  holds only the git-tracked files (gitignored personal data, caches and
  keystores are never copied), with a per-mutant throwaway
  `CLIPSHELF_DATA_DIR`; the checkout is never modified, mutant runs execute
  only the offline test suite (no network, no other commands), and nothing
  the harness creates is deleted.
- Scope: `DEFAULT_TARGETS` in `mutate.py` — the pure-logic domain modules.
  For a change-sized run use the delta gate below; view,
  command and gate-script modules (`scripts/`, `deploy/`,
  `check_licenses.py`) join the scope the same way. Tests, migrations and
  wiring (settings, urls) are never mutated (the suite is the oracle), and
  modules a branch deletes are skipped instead of failing the run.
- Delta gate: `python mutate.py --lines <ref>` mutates every mutable site on
  the lines that `git diff <ref>...HEAD` changed, in the in-scope modules of
  the scope rule above. In-scope modules without changed lines and sites on
  unchanged lines do not enter the run. A run whose changed lines hold no
  mutable site exits 0 with a note. A site counts as changed when its AST
  node starts on a changed line; a swap inside a multi-line expression whose
  node starts on an unchanged line does not enter the delta sample (the
  default-scope run owns it). Use the delta gate to check that the tests pin
  a late change: `--diff` samples whole changed modules, so its evenly
  spaced sample rarely lands on a changed line. On the v0.14.0 range
  (5cc544d..d68fce4, measured 2026-12-23), 1 of the 116 `--diff` sample
  sites sat on a changed line, while the delta run mutates all 49
  changed-line sites of the range, the new `_kill_group` and
  `_echoes_planted` branches included. The board maps its
  `test:mutation:delta <from> <to>` review command to this gate: run
  `python mutate.py --lines <from>` on the tree checked out at `<to>`.
- Release review: `python mutate.py --diff <previous tag> --max-mutants 116`
  samples 116 evenly spaced sites from every in-scope module the release
  touched, gate scripts included.
- Delta-scope record, release review of v0.13.1: `python mutate.py --diff
  v0.13.1 --max-mutants 116` at a6875e08 (2026-12-17) killed 78 of 116
  (67.2%): 33 survived, 5 NO_COVERAGE, 0 timeouts, wall 2653.7s.
  a6875e08 is an unreachable review side branch. The same change is
  aee98a4 on main, and no in-scope module differs between the two trees,
  so both trees draw the same 116-site sample. A repeat at aee98a4 can
  differ by the CLIP-240 `test_properties.py` delta between the two
  suites. The delta sample draws from every in-scope module that the
  release touched, so this score is not
  comparable with the 95.7% default-scope ratchet. The changed lines hold
  two sites that the new
  `TranscribeTests.test_child_main_reads_sys_argv_and_writes_one_json_line`
  kills: transcription.py:104 (the `argv is None` ternary) and
  transcription.py:117 (the stdout JSON line). The changed lines also hold
  the three `seed_demo.py` survivors (lines 44, 51, 163): the command is
  dev-only, refuses without `settings.DEBUG` and on a data directory that
  has users. The mutants there change only demo copy. The other 30
  survivors and the 5 NO_COVERAGE sites sit on lines that the release did
  not change, and the standing scope owns them.
- Gate: use the project Python 3.13 virtual environment and run
  `python mutate.py --max-mutants 116` from the repository root. For each of
  exactly 116 evenly spaced sites across `DEFAULT_TARGETS` (listed file/AST
  order), it runs only the tests that a baseline coverage pass caught on the
  mutated line; import-time lines run the whole suite commands that import
  the target. A line no test reaches reports NO_COVERAGE and counts like a
  survived mutant. For site count `S`, the chosen
  indices are `floor(i*S/116)` for `i = 0..115`; use the same commit and target
  list to repeat a score. The `DEFAULT_FAIL_UNDER` floor is 90%, the
  mutation guideline's cap. Re-measure after every scope or target-list
  change: a score below the floor fails the gate and needs new or
  strengthened tests, never a lower floor.
- The old stride sampler did **not** select the requested count: 950 sites with
  `--max-mutants 116` gave stride 9 and just 106 mutants (73/106 = 68.9% in
  the release review). The earlier 94/116 = 81.0% record cannot come from
  the 950-site tree with that sampler; an older 921-site tree would select 116
  at stride 8. The scores cannot be compared as a ratchet. Membership drift
  moves the evenly-spaced sampler the same way: growing the scope from 946
  to 956 sites swapped 99 of the 116 sampled sites.
- A suite that exits non-zero kills the mutant. A timeout is inconclusive:
  it counts like a survivor, never a kill, so a loaded host can only lower
  a score. The clean baseline of the fixed harness on the 1208-site scope
  is 111/116 = 95.7% (measured 2026-12-15, 0 timeouts, after the CLIP-214
  survivor pins). Earlier readings must not be the baseline: the review's
  76.7% was inflated by a stale-bytecode defect (a mutant could inherit the
  previous same-size mutant's `__pycache__` entry and fail on bytecode it
  never generated — false kills), and it ran on a 946-site sample sharing
  only 17/116 sites with this one; the 956-site tree measured 66.4% before
  the transport, admin-endpoint and CSRF tests landed, and the 2026-12-01
  tree measured 78.4% before its 25 unpinned sites were pinned. The five
  remaining survivors are behaviorally equivalent, each with evidence: the
  "" hostname fallback at lib.py:80 (its only consumer is the TERMINAL
  membership test, which neither value can satisfy), the dict-form
  ValidationError `code="invalid"` at asset_files.py:109 and :117 (Django's
  ValidationError discards the code kwarg for dict messages), the PIL draft
  hint mode at interpretation.py:453 (PIL ignores unknown draft modes; the
  later convert("RGB") normalizes the result), and the invisible-range end
  at interpretation.py:83 (chr(0xE01F0) fails isprintable(), which the only
  `_INVISIBLE_CHARS` consumer checks first). Inspect `KILLED` diagnostics
  before raising the floor; a score below 90 after re-measuring needs new
  or strengthened tests, not a lower floor.
- `python mutate.py self-check` verifies the harness. A sample is a practical
  gate, not the full-scope score; use `python mutate.py` for all sites.

## Dependency and build pinning

`requirements.txt` holds the version ranges. CI, the published image and the
local setup in this file install one hash-locked resolution of it — `requirements.lock`,
with per-platform wheel hashes for Windows development and linux/amd64 + arm64 —
so the audited set is the shipped set:

- `python scripts/lock_deps.py check` is deterministic: it resolves nothing
  against the live package index, so a commit's CI result cannot change when
  an upstream package ships a new release after the merge (the v0.12.0
  release shipped no image or APK for exactly that reason). It also never
  reads the clock or a release age, so a release that crosses the 7-day age
  gate between a green local run and the CI run cannot flip its verdict (the
  CLIP-102 and CLIP-104 red mains on 2026-11-23); `test_lock_deps.py` replays
  that timeline on a fake index at release ages 6 days 23 hours and 7 days
  1 hour. Only the non-blocking `drift` report moves with the clock. CI runs
  `check` as the blocking gate. It fails when `requirements.txt` names a package the lock
  does not pin, when a locked version does not satisfy that requirement's
  version range (so a security floor raised in `requirements.txt` fails CI
  until a `make` run regenerates the lock), when a lock pin carries no hash, or when a
  shipped platform
  (Windows, linux/amd64, linux/arm64) lacks a wheel matching the lock's
  hashes; pip reports a yanked pin during that validation, and a yanked pin
  fails the check too (pip installs yanked files under exact pins and
  pip-audit ignores yank status, so they must never ship).
- `python scripts/lock_deps.py drift` re-resolves `requirements.txt` against
  the live index and reports the drift: pins that would change, a pin the
  resolution dropped, an extra pin unrelated to the resolution, and a yanked
  pin. When pins changed it prints a ready-to-use conventional commit subject
  computed from those pins, with bump classes major, minor, patch, or change.
  The scheduled lock-drift workflow runs it daily and fails on drift; it
  never gates a commit or a tag. The one known exception is Django's
  win32-only `tzdata` marker dependency, which may be present in the lock but
  absent from a non-Windows resolution.
- `python scripts/lock_deps.py make` regenerates the lock — after changing
  `requirements.txt`, or when drift reports a new upstream release. It
  writes nothing when any platform has no wheel for a pin, and fails on
  yanked pins (pin an older release in `requirements.txt` instead) or on
  ungated additions that must be listed in `--fresh`.
- Both `make` and `drift` resolve only releases uploaded at least 7 days ago,
  so a new
  upstream release enters the lock (and turns `drift` red) one week after it
  appears; that age-gated pass resolves a floor-free copy of
  `requirements.txt` (lower bounds dropped, upper bounds kept), so a floor
  raised to a release younger than 7 days does not break the gate while the
  copy still resolves inside the real range. A newer pin already in the lock
  stays, and every keep
  pin (including marker-gated ones like `tzdata`) is held in the always-run
  held pass against the real `requirements.txt`.
  `python scripts/lock_deps.py make --fresh django` admits a security release
  of `django` at once; it exits naming the held pins to add when the fresh
  name does not move. On non-Windows hosts the lock's `tzdata` pin is carried
  into the resolution verbatim.
- `pip-audit` in CI audits the lock directly (`--no-deps`), never a fresh
  re-resolution.
- CI installs ruff and pip-audit from a second hash lock,
  `requirements-tools.lock`. `requirements-tools.txt` holds their exact pins. CI
  installs this lock into a separate virtual environment, so these tools do not
  change the environment of the tests. CI runs `check` on this lock too. When
  you change a pin, run
  `python scripts/lock_deps.py make requirements-tools.txt -o requirements-tools.lock`.

The image base is pinned by manifest digest (`python:3.15-slim@sha256:...`)
and every GitHub Action is pinned to a commit SHA. Bump these deliberately,
one review per bump; the publish workflow additionally verifies the built
image's installed packages against the lock before pushing.

The release workflows (`docker-publish` and `android-release`) restore no
GitHub Actions cache. A run on `main` can write a cache that a tag build reads,
so a poisoned entry can enter a release. The image build has no
`cache-from` or `cache-to`. The caches of `setup-buildx`, `setup-qemu` and
`setup-gradle` are off. `test_workflow_caches.py` checks this. Add a new release
workflow to `RELEASE_WORKFLOWS` in that test. The test also holds the install
lines of `ci.yml`, so a new or a changed install line fails it.

Android dependencies resolve without a checksum gate. The Gradle build
(`android/`) reads repositories in this order: `google()`, then Google's
Maven Central mirror `https://maven-central.storage-download.googleapis.com/maven2/`,
then `mavenCentral()` as the fallback. Maven Central itself lists that mirror
as `google-maven-central` in its `.meta/repository-metadata.xml`. The mirror
sits first because Maven Central rate-limits CI runners with HTTP 429 on the
large Robolectric android-all jars, and Gradle aborts resolution on a non-404
error instead of trying the next repository (ci.yml failed this way on
2026-12-24, run 51601927479). Trust basis: unlike the Python side, the
Android build verifies no artifact checksums — there is no
`android/gradle/verification-metadata.xml` and Gradle dependency locking is
off — so the build trusts the mirror to serve the same bytes as Maven
Central. That trust rests on the mirror's operator (Google, announced
2015-11-05) and on Maven Central naming the mirror in the metadata file
above; the mirror's own index page states "This is not an officially
supported Google product".

## Licenses

Bundled third-party code is inventoried in
[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) and gated by
`check_licenses.py` against `license_inventory.toml`. The bundled Archivo font
is OFL-1.1, which the inventory allows for font files only.
`check_licenses.py` does not scan fonts, so its notice and `[fonts.entries]`
change by hand.
