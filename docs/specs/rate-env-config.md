# Spec: rate-limit env configuration

Task CLIP-222. `docs/operations.md` documents `CLIPSHELF_CAPTURE_RATE`,
`CLIPSHELF_JOB_RETRY_RATE`, `CLIPSHELF_IMPORT_RATE`, `CLIPSHELF_FOLLOW_RATE`
(and the older `CLIPSHELF_COLLECTION_INVITE_RATE`,
`CLIPSHELF_SUGGEST_TAGS_RATE`) as configuration values. No code read them
from the environment: `clipshelf/views.py` read them with
`getattr(settings, ...)`, and `clipshelf/project/settings.py` never defined
them, so an exported value was a silent no-op. This task makes the six names
real environment settings.

## Behavior

- `clipshelf/project/settings.py` reads the six names from `os.environ` at
  boot and defines them as Django settings with the documented defaults:
  - `CLIPSHELF_CAPTURE_RATE` — `30/h/user` (capture POSTs)
  - `CLIPSHELF_JOB_RETRY_RATE` — `20/h/user` ("Try again" presses)
  - `CLIPSHELF_IMPORT_RATE` — `10/h/user` (import upload POSTs)
  - `CLIPSHELF_FOLLOW_RATE` — `10/h/user` (follow create POSTs)
  - `CLIPSHELF_COLLECTION_INVITE_RATE` — `20/h/user` (collection invites)
  - `CLIPSHELF_SUGGEST_TAGS_RATE` — `3/m/user` (tag suggestions)
- Grammar: `count/period/user`; period `s`, `m`, `h` or `d`; count a
  non-negative integer; a float period multiplier (`1.5h`) is allowed, as
  allauth's parser accepts.
- The window (multiplier times the unit, in seconds) must be finite and
  greater than zero (CLIP-230). allauth's `apply_rate` drops every earlier
  hit when the window is zero, so a zero window admits every request. The
  validator refuses `1/0s/user`, `1/0.0h/user`, a window that underflows
  to zero, and a window that overflows to infinity.
- Blank behaves as unset: compose.yaml passes `""` when the `.env` omits
  the name, like `CLIPSHELF_MAX_IMPORT_BYTES`.
- An invalid value raises `ImproperlyConfigured` at boot: the server refuses
  to start instead of silently keeping the default.
- Validation is stricter than allauth's parser on purpose: the two-part form
  (`30/h`, per-IP) and the `ip`/`key` scopes are refused. The six budgets are
  per-user (`views.py` passes `user=user`); a per-IP value would silently
  collapse a LAN behind one proxy address into one bucket, and `key` would
  raise allauth's `ImproperlyConfigured` only at request time (HTTP 500).
- `clipshelf/views.py` keeps its `getattr(settings, ...)` reads; no view
  changes.
- `compose.yaml` and `deploy/clipshelf.env.example` pass the six names;
  `docs/configuration.md` documents them; `docs/operations.md` points there.

## Error cases

- Malformed value (wrong shape, unknown period, negative or non-integer
  count) or a window that is zero or not finite: boot fails with
  `ImproperlyConfigured` naming the variable.
- Unset or blank value: documented default, no error.

## Acceptance checks

- A test sets `CLIPSHELF_CAPTURE_RATE=1/h/user` and the second distinct
  capture POST answers HTTP 429 (`test_library.py`).
- Subprocess boot tests: unset keeps all six defaults; an exported value
  lands in settings; an invalid value fails the boot with the variable
  named (`test_library.py`).
- Subprocess boot tests: `1/0s/user` and `1/0.0h/user` fail the boot with
  the variable named; `1/0.5h/user` boots and its second distinct capture
  POST answers HTTP 429 (`test_library.py`).
- Property: the validator accepts per-user rate strings that allauth's
  `parse_rate` parses with a finite duration greater than zero; it refuses
  anything allauth refuses, and every zero or non-finite window, with
  `ImproperlyConfigured` (`test_properties.py`).

## Non-goals

- No change to budget semantics (process-local cache, per process, reset on
  restart) — see operations.md.
- No admin UI or API for the rates; no shared-cache backend.
- allauth's own `ACCOUNT_RATE_LIMITS` (login, password) stays untouched.
- Per-IP and per-key scoping of these six budgets stays unsupported.

## Alternatives considered

- Docs-only fix (state the names are code constants): rejected — the names
  exist so operators can tune the budgets; leaving them dead keeps the
  silent no-op this task reports.
- Validate by calling allauth's `parse_rate` from `settings.py`: rejected —
  importing allauth while the settings module loads couples two import-time
  surfaces; a local regex mirrors the grammar.
