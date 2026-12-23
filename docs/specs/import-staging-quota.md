# Per-user import staging quota

Task CLIP-268. Review lead: per-user import limits bound each upload, but no
aggregate bound limits the retained upload spools under
`DATA_DIR/staging/`. At the defaults (`CLIPSHELF_IMPORT_RATE` 10 uploads per
hour per user, `CLIPSHELF_MAX_IMPORT_BYTES` 32 MiB), one member can retain
10 x 32 MiB x 24 h x 30 days = 225 GiB of spool JSON inside the 30-day
retention window. The staging volume also holds the SQLite database and
retained assets, so exhaustion fails writes for all users.

## Decision

Bound the accumulation in code, and keep the docs in agreement. A docs-only
answer leaves the whole 225 GiB allowance inside the retention window; the
quota bounds it while the docs still name the math and the `clean --execute`
schedule.

## Behavior

- New setting `CLIPSHELF_MAX_IMPORT_STAGING_BYTES`: the maximum total size of
  spooled upload JSON (`staging/import-<hex>.json` files named by
  `manifest["staging"]`) that one user may retain. Default `1073741824`
  (1 GiB). Parsed like `CLIPSHELF_MAX_IMPORT_BYTES`: `int()` of the
  environment value, blank behaves as unset. Read at request time, never
  cached at import time.
- Admission check in `api_import` (clipshelf/views.py), after the rate-limit
  consume and before the element budget check:
  1. Sum the sizes of the user's existing staging spool files across all that
     user's `ImportRecord` rows (every status; missing files count as 0).
  2. When the sum plus the incoming upload size passes the quota, delete the
     oldest staging spools of that user's finished records (done or error,
     oldest completion time first, upload time as fallback) until the
     incoming upload fits. Eviction unlinks the file only; the manifest keeps
     its path, because the sweep and `clean` already treat a missing file as
     unreachable. Eviction never writes to the database.
  3. When it still does not fit — live (pending or running) spools alone can
     exceed the quota — answer `429` with a detail that names the quota
     setting and its value. No record is created; the request's own transient
     spool is removed by the existing failure handler, so the spool count
     stops growing.
- Replays (same digest) and requeues behave as before. The quota check runs
  after the replay return and the rate-limit consume. A replay spends no
  rate budget and retains no bytes. A quota refusal spends one import count
  and retains no bytes. The consume runs first because it sheds load before
  the quota pass, which queries the import records of the user.

## Boundaries and error cases

- The quota counts only spooled upload JSON. Job staging dirs
  (`staging/job-<id>`) and import media dirs (`staging/import-<hex>/`,
  `manifest["media_staging"]`, `manifest["retained_media_staging"]`) stay on
  the 30-day retention rule only. This scope matches the review lead.
- A missing spool file counts as 0 bytes; eviction tolerates a missing file
  and an `OSError` on unlink.
- `upload.size` missing counts as 0 for the check; the write loop still
  enforces `CLIPSHELF_MAX_IMPORT_BYTES`.
- Two concurrent uploads of one user can both pass the check before either
  retains its spool; the overshoot is bounded by the concurrent request
  count (waitress defaults to 4 threads).
- Quota `0` (or negative) refuses every new upload of that user; operators
  who set it own that result.

## Acceptance checks

- A test fills one user's quota, uploads again, and sees `429` with the
  quota named in the body; the staging file count does not grow.
- A test proves eviction: the oldest finished spool is gone, the newer
  finished spools and the new record's spool remain, and the retained sum
  stays within the quota.
- A test proves live work never evicts: a pending record keeps its spool,
  and the upload that only live bytes block answers `429`.
- `sh scripts/test.sh` passes at the fixed tree; docs/operations.md and
  docs/configuration.md agree with the code on the numbers
  (10/h x 32 MiB x 30 days = 225 GiB; quota default 1 GiB).

## Non-goals

- No change to the 30-day retention window or the sweep rules.
- No quota on job staging dirs or import media dirs.
- No new pip dependency; no property-based setup change (the check is a
  size bound, not a parser).

## Alternatives considered

- Docs only (document the operator duty and monitoring line): rejected as
  the sole fix, because it leaves the 225 GiB allowance real; adopted in
  parallel for the operator-facing numbers.
- Lower the retention window for spool JSON: rejected; it changes the audit
  contract that operations.md states today.

## Risks

- The quota pass adds one `ImportRecord` query and one `stat()` per named
  file to every accepted upload. The query streams SQL-extracted manifest
  keys only (`staging`, `status`, `completed_at`, plus `created_at`) with
  `iterator()`: a done manifest can be many MB (the import result embeds
  the legacy `seen` map verbatim), and that JSON is never transferred or
  decoded in full. Record counts per user stay near rate x retention
  (about 7200 at the defaults), so each row costs three small scalars.
- Eviction removes audit material early; the receipt and result live in the
  database manifest, so no code path reads an evicted spool again.

## Detailed Implementation Plan

1. `clipshelf/project/settings.py`: add `CLIPSHELF_MAX_IMPORT_STAGING_BYTES`
   next to `CLIPSHELF_MAX_IMPORT_BYTES`.
2. `clipshelf/services.py`: add `staging_quota_room(user, incoming_bytes)`
   near the import admission helpers; returns `True` when the upload fits,
   evicting oldest finished spools first.
3. `clipshelf/views.py`: call it in `api_import` after the rate-limit
   consume; raise `ApiError(429, ...)` with the quota named when it returns
   `False`.
4. `deploy/clipshelf.env.example`: list the new variable.
5. Root test file that already covers import admission or staging (extend,
   do not create a new file unless unavoidable; a new file joins
   `scripts/test.sh` in the same commit).
6. `docs/configuration.md` (Import ceiling section) and
   `docs/operations.md` (staging retention section): document the setting,
   the math, and the schedule duty.
