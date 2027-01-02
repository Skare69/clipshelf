# Operations

This file lists the operator tasks: staging cleanup, backup, and restore.

## Staging retention and cleanup

Acquisition and import work spools bytes under `<data dir>/staging/` before
publication. Everything there is owned: a job owns `staging/job-<id>` (its
rejected or unpublished media, up to the 256 MiB direct-link ceiling), an
import owns its spooled upload JSON plus a `staging/import-<hex>` media
directory for its fetched bytes. Active work is never eligible for cleanup;
finished work is kept for 30 days after completion for audit and replay.
`python clipshelf.py clean` lists those candidates (paths and sizes) and
deletes nothing. `python clipshelf.py clean --execute` takes the exclusive
data lock (stop web/worker first — the controlled write pause), rechecks each
candidate under the lock, and deletes only paths that are still expired,
skipping (printing, never deleting) anything reactivated after listing.
Unowned staging files are never touched by the command — inspect
and remove those by hand after checking no import or job refers to them.
In Docker the image entrypoint accepts only `serve`, `worker`, `migrate`,
`bootstrap` and `check`, so name Python explicitly:

```
docker compose run --rm --entrypoint python web clipshelf.py clean --execute
```

Without a per-user bound, one member can retain 10 uploads/hour x 32 MiB x
30 days = about 225 GiB of spool JSON inside the 30-day retention window.
`CLIPSHELF_MAX_IMPORT_STAGING_BYTES` (default 1 GiB) bounds each member's
retained spool JSON. At admission the server deletes the member's oldest
finished spools (done or error) until the new upload fits; a request that
still does not fit answers 429 with the quota named. Job staging directories
and import media directories follow only the 30-day retention; the quota
does not cover them. `CLIPSHELF_IMPORT_BUDGET_BYTES` (default 2 GiB) bounds
what one import writes there: the import's budget charges every media byte
it fetches, decodes, or adopts — browser-export slides and videos, the page
an interpreted item fetches inline, and extractor output. When the allowance
is spent, the import stops storing media; the remaining media items fail
with an `import media byte budget exhausted` warning, and the import keeps
the media it staged before. This bound caps one import, not what all users
retain: no per-user bound on published asset bytes exists. Run
`python clipshelf.py clean --execute` on a schedule
to remove expired work. Use the candidate total that `clean` prints (the sum
over `DATA_DIR/staging`) as the monitoring line for staging size.

Verification leftovers on a development machine (regression fixtures and
restore drills: `clipshelf-*`, `cs-src-*`, `restore-*` directories and probe
databases in the OS temp directory) are disposable by policy; the test suite
removes its own fixtures, and the server never scans the OS temp directory.

## Import parse memory budget

`json.load()` is not a streaming parser. It builds every element of the
import body before the shape check runs. The admitted cost has two shapes.

Empty-array floods cost about 26 MiB of peak RSS per MiB of body: the
default 32 MiB ceiling (`CLIPSHELF_MAX_IMPORT_BYTES`) built about 830 MiB
of list objects, and the web process runs waitress with its default four
threads, so four parallel floods asked for about 3.3 GiB. Admission now
counts the structural characters `[ { , :` outside string literals and
refuses a body past `MAX_IMPORT_ELEMENTS` (250000, clipshelf/imports.py)
with a 400. The scanner decodes the bytes exactly like the parser
(UTF-8, UTF-16, UTF-32), so a wide encoding cannot hide elements from
the count. The count walks the file in 64 KiB chunks, so the scan adds
no peak memory. The largest admitted flood holds 125000 empty arrays and
parses to about 9 MiB of Python objects. The worker re-parses the staged
file under the same cap.

String contents do not count as elements. A body of a few giant string
literals is admitted and rides the upload ceiling alone, and one astral
character (an emoji is enough) makes CPython store the whole string as
four bytes per character: a 4 MiB string then occupies 16777280 bytes.
Poisoned 64 KiB strings measure about 9 MiB of peak RSS per MiB of body,
about 286 MiB at the 32 MiB ceiling. Four parallel string-heavy imports
ask for about 1.2 GiB.

Size the container memory for the web and worker baseline plus about
1.25 GiB of import headroom, or set a lower `CLIPSHELF_MAX_IMPORT_BYTES`
in the compose environment when the host is smaller: string-heavy parse
memory stays near 9 MiB of RSS per MiB of body at any ceiling.
Re-measure after a Python upgrade with
`python3 scripts/bench_import_parse.py`; run it once with `--arrays` and
once with `--strings`. The script prints the peak RSS per body size and
needs about 850 MB free for the 32 MiB probes. Measured on 2026-11-24
with CPython 3.13.5: arrays 4 MiB body 108 MiB peak RSS, 8 MiB 216 MiB,
16 MiB 433 MiB, 32 MiB 833 MiB; poisoned strings 4 MiB 34 MiB, 8 MiB
70 MiB, 16 MiB 142 MiB, 32 MiB 286 MiB.

## Import write-lock budget

An import writes all its rows in one SQLite write transaction. Other
users' writes (captures, job updates) wait up to the 30 s `busy_timeout`,
then fail. A legacy `seen` or `removed` URL writes up to three `History`
rows. Admission and the import engine refuse more than
`MAX_IMPORT_HISTORY` (10000, clipshelf/services.py) `seen` and `removed`
URLs together with a 400. The cap limits the count of history rows, not
the lock time. The same transaction also writes the links and prompts of
the import, and the lock time depends on the storage.

To split a legacy `library.json`:

1. Split the export into files below all import limits.
2. Put removed history in JSON files that contain no links or prompts.
   Give each history file `"links": {}` and a `removed` object with its keys.
   Keep every `removed` key, even if it is an alias.
3. Use the same account and collection for all files.
4. Import the history files first.
   Wait for each history import to succeed before you import any links.

Upload acceptance does not mean success. On the server, run
`python3 clipshelf.py pending --user <email>`. This command lists open imports
for the account, even imports with errors.
Wait until the history import no longer appears in the list.
A later history import does not delete links that the importer already added.

Measured on 2026-11-25 with
`python3 scripts/bench_import_history.py <urls>` on the local disk of a
development container, with an import that has no links or prompts:
10000 URLs (30000 rows) held the write lock for 2.3 s to 2.9 s, and
125000 URLs (375000 rows) held it for 32 s, so a concurrent capture
failed. The script does not measure imports with links, or the deployed
storage. Run it with `CLIPSHELF_DATA_DIR` set to a throwaway directory.

An imported item with media also writes a `Job`, its `Asset` rows and its
source in the same transaction. The import hashes and measures the asset
files before the transaction starts, so the lock covers only row writes.
Measured on 2026-11-27 with
`python3 scripts/bench_import_assets.py <media_items> <images> <link_items>`
on the same kind of disk, with the query log off as in a deployment:

| Import | Lock with hashing inside | Lock with hashing before |
| --- | --- | --- |
| 5000 items x 16 images (80000 assets) | 52.8 s | 38.5 s |
| 5000 items x 1 image | 34.1 s | 34.9 s |
| 5000 link-only items | not measured | 11.4 s |
| 2000 items x 16 images, 3000 link-only items | not measured | 23.1 s |
| 1000 items x 16 images, 4000 link-only items | not measured | 16.6 s |

In each run above 30 s, a concurrent capture failed with "database is
locked". The writes for each item with media cost most of the lock time,
not the asset count. Thus admission and the import engine refuse an
import with a 400 when it has more than `MAX_IMPORT_MEDIA_ITEMS` (1000)
items with media, or more than `MAX_IMPORT_MEDIA_FILES` (16000) media
files (clipshelf/services.py). An item with media has images, a video or
a cached page. An interpreted legacy item also counts, because the import
fetches its page. The last row of the table is the largest import that
admission accepts. The 10000 history URLs that admission also accepts add
2 s to 3 s (measured separately, see above). When a legacy export exceeds a
media cap, follow the split steps above.

These caps budget for one import: about 16.6 s for media and links, plus
the separately measured 2 s to 3 s for history. They cannot protect the
30 s `busy_timeout` when multiple import writers queue. Two imports can
hold the write lock in succession beyond that timeout.

`worker.main` therefore permits only one import at a time, even with
`llm_concurrency` set to 3 through 8. The limit covers the complete
`_run_import` future, not only its row transaction. Later imports stay
pending until the active import ends. The coordinator OS lock permits
only one worker coordinator per data directory. At concurrency 2 or more,
capture jobs can use the other pool slots. At concurrency 1, imports
still run, and `--once` still drains claimable work.

These timings apply only to the local-disk measurements above. They are
not a hard deadline for every disk or a guarantee of SQLite lock fairness.

After the fetch, the import engine counts the assets that it actually
acquired, and refuses the import before any write when they pass the same
caps. An inline page fetch and a cached page can add assets that the
payload does not reference. `test_migration.ImportWriteLockTests` runs the
largest import that admission accepts with a concurrent capture in the
normal suite: the capture must get through.

`tiktok-extract.js` and `whatsapp-extract.js` stop one run at the same
caps. The next run exports the remaining posts or messages.

`tiktok-extract.js` also stops a run when its popup closes or shows a page
of another origin. The panel then keeps the links that the run did not read.
It also keeps each link that gave no data after the last good post. These
links go last, so that the next run tries the other links first. The tab
cannot close a popup that shows a page of another origin. The panel then
tells you to close that window.

## Local Whisper transcription

For videos without captions, the worker attempts local Whisper transcription before interpretation.
See [model setup](configuration.md#clipshelf_whisper_model).

Each video attempt has two separate phase timeouts:

- ffmpeg audio decode: `DECODE_TIMEOUT=300` seconds (5 minutes).
- The pywhispercpp/Whisper child: `TRANSCRIBE_TIMEOUT=1800` seconds (30 minutes), after decode.

These limits apply to separate phases, not the whole job.
A failed or timed-out attempt adds a warning, and interpretation continues.
An attempt that finds no speech also adds a warning.
Each Whisper child loads the model and decoded audio into RAM and uses at most four CPU threads.

### Local transcription slot

Local transcription has one fixed slot per process (`TRANSCRIBE_SLOTS = 1`).
The slot covers both ffmpeg audio decode and the Whisper child process.
It stays held through result parsing and temporary file cleanup.
Success or failure releases the slot.

The LLM **Concurrent requests** setting does not change this bound.
Other transcription calls wait for the slot and still occupy worker threads.
The cap does not reserve worker threads for other jobs.

## LLM request rate limits

Interpretation bills the operator's LLM key, so the endpoints that create
work run under per-user request rate limits.

One capture POST creates one job per URL in the text
(`clipshelf/services.py`), and the budgets count requests, not URLs. One
job attempt makes at most 3 model calls: the first call, one
doubled-limit retry after a length cap, and one malformed-output retry.
`Job.MAX_ATTEMPTS` (5, `clipshelf/models.py`) bounds one automatic
failure streak: the job blocks at the cap, so one streak costs at most
15 model calls, each with up to 8000 output tokens (admin setting,
default 4000), plus the prompt tokens. A manual "Try again" press
ignores the cap: `Job.requeue` requeues the row and the worker runs it
without an attempts check, so each press adds up to 3 more calls, and a
press on a done job can start a new 5-attempt streak. The retry budget
below bounds the press rate. The worker adds each attempt's usage to
`Job.prompt_tokens` and `Job.completion_tokens`.

Four budgets use the process-local cache (per process, reset on restart;
the same machinery as the invitation and tag-suggestion budgets):

- Captures: `CLIPSHELF_CAPTURE_RATE`, default `30/h/user`, one count per
  capture POST.
- Retries: `CLIPSHELF_JOB_RETRY_RATE`, default `20/h/user`, one count per
  "Try again" press.
- Imports: `CLIPSHELF_IMPORT_RATE`, default `10/h/user`, one count per
  upload POST. A URL-only item queues one interpreted job like a capture.
- Follows: `CLIPSHELF_FOLLOW_RATE`, default `10/h/user`, one count per
  follow create POST. The first listing of a follow queues one capture
  per capped post; an unfollow drops the seen ledger, so a recreate
  loop would re-queue the same posts.

The request counts do not bound the model work that one admitted request
can queue. A capture holds up to 50 URLs (`MAX_URLS`,
`clipshelf/services.py`). An import holds up to 5000 items
(`MAX_IMPORT_ITEMS`). A full backfill of a new follow queues up to 200
posts (`PROFILE_LIST_MAX`, `clipshelf/acquisition.py`).

### Per-user pending-job bound

The worker claims queued jobs from one shared FIFO for every user, at most
`llm_concurrency` jobs at once (admin setting, default 2, capped at 8). The
FIFO orders by arrival: oldest capture first, ties by job id. `retry_at`
only gates claimability, so a due retry claims at its capture's arrival
slot.
Admission bounds what one member can hold in that FIFO:
`MAX_PENDING_JOBS` = `MAX_IMPORT_ITEMS` (5000) pending jobs — queued,
running, and retry rows, plus jobs blocked with `llm-not-configured` (the
worker re-claims them once the LLM is set) — across all their captures
and imports. An admission that would pass the bound answers HTTP 429 and
admits no work.
A follow listing stops queueing at the bound; its unseen posts queue on a
later cycle. An admitted import creates its jobs only when the worker runs
it, so its whole item count counts against the bound from admission until
the record finishes. Two admitted 2500-item imports fill the bound; the
next admission answers 429 until the worker finishes one of them. Records
admitted before this release carry no item reserve; they count only their
already-created jobs until they drain. The bound counts jobs, not
requests, so it covers the fan-out above. It is a fixed cap, not a
setting; it shares the import item cap.

One admitted 5000-item import can still hold the worker alone. The drain
time is near `job count / concurrency` times the per-job fetch and
interpretation time, and each interpretation bills the operator's LLM key.
With the default concurrency of 2 and a multi-second interpretation, a
full import takes hours. Lower `CLIPSHELF_IMPORT_RATE` or the item cap if
that is unacceptable for your capture latency.

An over-budget request answers HTTP 429 and admits no work. The values are
environment variables with the defaults above; the rate-string grammar and
the two older budgets are in [configuration.md](configuration.md#rate-limits). The token
counters have no spending limit; sum the job rows yourself when you need
a per-user daily figure.

## Invitation mail recovery

The delivery job stamps the invitation row (`mailed_at`,
clipshelf/accounts.py) before it sends the mail. The stamp reserves the
row, so two jobs that run at once cannot both send. The stamp also
starts the 10-minute resend cooldown
(`COLLECTION_INVITE_MAIL_COOLDOWN`). A new invite inside that window
stays quiet, and the already-mailed token stays live.

A stop of the web process between the stamp and the send leaves the row
live and stamped, and the invitee never received the link. Nothing
re-sends that invitation on its own.

The invitation log lines shape the address as `d***@example.com`. A
failed send logs its exception traceback, which can contain the full
address that the mail server refused:

```
collection invitation to d***@example.com stamped for delivery (collection <id>)
collection invitation mail handed to the smtp mail backend for d***@example.com
```

The logs cannot show whether a stamp's mail reached the invitee. A
stamp line without a handoff line can mean a lost send, or a stop after
the mail server already accepted the message. A handoff line for one
collection says nothing about another collection's mail to the same
address.

Two recovery options exist. Wait for the 10-minute cooldown. Then
invite the mailbox again from the app. The new invite mails a new link.
Or run the resend command once. It handles exactly one collection and
mailbox, and it invites the address again, as the owner would:

```
python3 clipshelf.py resend_invitation --collection <uuid> --email <address>
```

Both options are required, and an empty value is an error. The command
runs the delivery job in place and prints one line with what the job
did. A stamp does not prove a delivery, so a mailbox can get a second
mail. In Docker, name Python explicitly:

```
docker compose run --rm --entrypoint python web clipshelf.py resend_invitation --collection <uuid> --email <address>
```

## Backup and restore

`backup` writes a new directory (the path must not exist yet): a SQLite
backup API snapshot `db.sqlite3`, `assets/`, `manifest.json`, and
`SECRETS.json` (mode 0600) when the instance has secrets — protect it.
Everything clipshelf creates is private to the running account: the process
pins umask 077, so the data directory is 0700 and `db.sqlite3`, the WAL/SHM
sidecars, assets and backup contents are 0600/0700. Directories created by
older versions keep their old modes — run `chmod -R go-rwx` on the data
directory and on existing backups once.
`restore` accepts only an empty, isolated data directory and refuses one that
already holds a database. Both take the exclusive data lock: stop web and
worker first.

Restore publishes the snapshot's access state as it was. A membership removed
after the backup comes back when you serve the restored data. An account
disabled after the backup comes back enabled. A password changed after the
backup reverts to its snapshot value, so the old password works again until
the account changes it.

Restore itself expires every snapshot session and bumps every account's
`session_version`. Cookies and API session tokens from before the restore
never validate, and every user must log in again. Restore also expires every
invitation link that the snapshot holds live: admin signup invitations and
shared-collection invitation links. Restore removes every API key row from
the restored database. Users create new API keys after a restore.

A link revoked after the backup stays dead. Every link that was live at
backup time is dead too. Send new invitations to anyone who still needs one.
Check the snapshot's memberships and account states against your revocation
records. Remove members and disable accounts again where the snapshot came
back with old state. Reset the passwords that changed after the backup,
before you serve the restored data.

```
CLIPSHELF_DATA_DIR=./data .venv/bin/python clipshelf.py backup --output /backups/clipshelf-2026-10-06
CLIPSHELF_DATA_DIR=./restored .venv/bin/python clipshelf.py restore --input /backups/clipshelf-2026-10-06
```

In Docker, pass the entrypoint and mount the backup path. The host backup
directory and the empty restore directory must belong to
`CLIPSHELF_UID`/`CLIPSHELF_GID`:

```
docker compose stop web worker
docker compose run --rm -v /tank/backups:/backups --entrypoint python web clipshelf.py backup --output /backups/clipshelf-2026-10-06
CLIPSHELF_DATA_DIR=/tank/clipshelf-restore docker compose run --rm -v /tank/backups:/backups:ro --entrypoint python web clipshelf.py restore --input /backups/clipshelf-2026-10-06
```

Restore prints the secrets to set before you serve the restored data: put
`SECRET_KEY` from `SECRETS.json` into `CLIPSHELF_SECRET_KEY` and
`EMAIL_HOST_PASSWORD` into `CLIPSHELF_SMTP_PASSWORD`.
