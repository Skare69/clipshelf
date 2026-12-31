# How clipshelf works

Clipshelf is a self-hosted link shelf. A person shares a link from a phone or
pastes text in the web UI. The server fetches what is actually in the post
(page text, TikTok video with captions, photo carousels slide by slide), a
vision model that the operator hosts turns that material into typed entries
(links, repos, prompts) with a summary and a category, and the library holds
the result. It runs as one Docker image with two processes, a web process and
a worker, over one SQLite database and one media directory.

## Architecture

```mermaid
flowchart LR
  phone["Android app"] -->|"outbox POST /api/captures"| web
  browser["Web UI"] -->|"fetch JSON"| web
  exporter["Browser export scripts"] -->|"tiktok.json or library.json"| web
  web["Django web process"] -->|"Capture rows, queued Job rows"| data["Data dir"]
  worker["Worker process"] -->|"claim jobs and imports"| data
  worker -->|"fetch public material"| acquire["Acquisition"]
  acquire -->|"staged bytes, published assets"| data
  worker -->|"capture material"| interpret["Interpretation"]
  interpret -->|"chat completions POST"| model["Model endpoint"]
  interpret -->|"screen_material"| judge["TypeSafe screening"]
  worker -->|"screen_findings verdict"| judge
  worker -->|"publish entries and prompts"| data
  worker -->|"run staged imports"| importEngine["Import engine"]
  importEngine -->|"entries from exports"| data
```

- **Android app** — `android/app/src/main/java/dev/clipshelf/app/` (share receiver, durable outbox, background delivery)
- **Web UI** — `clipshelf/templates/`, `clipshelf/static/` (Django templates, vanilla JS, no build step)
- **Django web process** — `clipshelf/cli.py` (`serve`, Waitress on `clipshelf/project/wsgi.py`); routes in `clipshelf/urls.py`, JSON API in `clipshelf/views.py` (`api_captures`, `api_entries`, `api_import`, `api_job_retry`, `api_follows`, `api_feed`), accounts in `clipshelf/accounts.py` (django-allauth), admin endpoints in `clipshelf/admin_views.py`, first-run wizard in `clipshelf/setup.py`
- **Worker process** — `clipshelf/management/commands/worker.py` starts `clipshelf/worker.py` `main()`: claims jobs (`_claim`, `_claim_batch`), acquires, transcribes, interprets, publishes, drains imports (`_claim_imports`, `_run_import`), and checks followed sources (`_claim_sources`)
- **Followed sources** — `clipshelf/follows.py` (`create_follow`, `check_source`): profile listings over `clipshelf/acquisition.py` `list_profile_posts` (yt-dlp `--flat-playlist`, ids and URLs only), the `SeenPost` ledger, and the schedule settings on `ServerSettings`
- **Acquisition** — `clipshelf/acquisition.py` (`acquire`, `_acquire_page`, `_acquire_tiktok`) over `clipshelf/network.py` (`validate_url`, `fetch_public`, public-IP pinning, `extractor_egress` proxy)
- **Local transcription** — `clipshelf/transcription.py` uses `ffmpeg` to decode the first audio track into temporary 16 kHz mono float32 PCM. A Python child process uses `pywhispercpp` with the local Whisper model.
- **Interpretation** — `clipshelf/interpretation.py` (`interpret`, one or more OpenAI-compatible `POST /chat/completions` per attempt: one malformed-output retry and one doubled-limit retry on `finish_reason=length`; output limit from Admin → Max output tokens)
- **TypeSafe screening** — `clipshelf/judgment.py` (`screen_material` before the model, `screen_findings` before publishing) and `clipshelf/services.py` `screening_gate`; optional, fail-open
- **Import engine** — `clipshelf/imports.py` (`run_staged_import`, `_commit_import`), admitted by `clipshelf/views.py` `api_import` or the `import_library` command (`clipshelf/management/commands/import_library.py`)
- **Publication** — `clipshelf/services.py` (`accept_capture`, `store_source`, `store_findings`) and `clipshelf/publication.py` (`contribute_link`, `publish_prompt`, dedup keys, tombstones)
- **Browser export scripts** — `tiktok-extract.js`, `whatsapp-extract.js` (run in the operator's browser; the server never takes login cookies)
- **Data dir** — `CLIPSHELF_DATA_DIR`: `db.sqlite3` (schema in `clipshelf/models.py`: `User`, `Collection`, `Membership`, `Capture`, `Job`, `Entry`, `Contribution`, `History`, `Asset`, `ServerSettings`, `Invitation`, `ImportRecord`, `ImportRequest`, `FollowedSource`, `SeenPost`), `assets/` (retained media via `clipshelf/asset_files.py`), `staging/` (acquisition and import scratch, 30-day retention, `clean` command)
- **Model endpoint** — any OpenAI-compatible vision endpoint the admin configures (external, not in this repo)

The container runs both roles from one image: `Dockerfile` `ENTRYPOINT deploy/entrypoint.py`, `CMD serve`; `compose.yaml` defines the `web` and `worker` services plus the ops one-shots `bootstrap` and `verify`.

## The loop

1. **Capture** — share to the Android app (saved on the phone first, delivered in
   the background) or paste into the web UI. Each capture returns a receipt; a
   retry with the same request id never duplicates it.
2. **Acquire** — the worker resolves the URL and fetches what is public: page
   text, TikTok video with available captions, photo carousels slide by slide.
   Blocked or login-only posts stay saved with an honest warning and a retry or
   `tiktok.json` import path.
3. **Transcribe** — for a video without captions, the worker transcribes the
   retained video file locally before interpretation. A prior failed or
   no-speech attempt skips this step until the operator uses **Retry**.
   The worker adds the transcript to the source and entry text and marks
   captions as `local-asr`. Failure or no speech adds a warning, but
   interpretation continues without a transcript.
4. **Interpret** — one admin-managed OpenAI-compatible endpoint (any local or
   remote vision model) reads the acquired material and returns repos, prompts,
   links and a category, with warnings for anything it could not see or verify.
   A text capture sees the collection's category labels and reuses one when
   it fits. An image capture sees no labels; the worker maps its reply onto
   an existing name when the two names are equal after the folds of
   `_variant_words` — case; whitespace, dashes, quotes and brackets between
   words; sentence punctuation at the end of a word, so a dot that starts or
   sits inside a word stays; one plural s off a word of at least 5 characters
   whose s is lower case — and names a new one only when none matches. The
   fold merges long names that differ only by that plural s (`Pandas` lands
   in `Panda`, `Windows` in `Window`, `Teams` in `Team`, `Sales` in `Sale`).
   GitHub READMEs are interpreted too; Hugging Face, arXiv
   and Colab pages stay metadata only.
   Pick a provider from the list — OpenAI, Anthropic, Gemini, OpenRouter, Groq,
   Mistral, xAI, Z.AI, Ollama, llama.cpp, LM Studio, vLLM, or anything else you type —
   and the model names are fetched from that endpoint rather than guessed.

   The fetch pass starts after the first model call returns: the worker
   re-verifies the github.com and gist.github.com URLs that occur in the
   acquired material — `_verify_urls` (`clipshelf/interpretation.py`) fetches
   at most 20 of them, 64 KiB each, and only the material selects and orders
   them; model output never triggers a fetch, and an unreachable model
   endpoint costs no fetches. Only screening flags at or above the action
   threshold (`judgment.ACTION_STEER`, 0.70) skip these fetches; a lower
   review-level flag does not. After the model answers, `_warn_unverified_urls` adds an
   "unverified" warning to every emitted link whose fetch failed, so a failed
   check warns instead of blocking. Emitted URLs that the 20-URL cap
   dropped get a "N URL(s) not re-verified" warning with the exact count;
   the capture's own URL never takes a fetch slot, because acquisition
   fetched it already, and alias spellings (case, scheme, www, fragment,
   trailing slash) of one URL share a slot.
5. **Browse** — Library and Inbox per collection, search, categories, source
   viewing, retry. Collections are the access boundary: everyone has a private
   Personal collection, shared collections have explicit members.

Captured pages are untrusted input. Optionally, clipshelf screens each capture
for prompt injection with a TypeSafe System One battery before it reaches the
model, and screens its findings before publishing — imported items included:
when screening flags an import, its install command, summary and interpreted
flag are withheld with the findings, and only a blocked job remains. Paste the
key into **Admin →
Screening** (or set `TYPESAFE_API_KEY` in the compose `.env`) and press Test.
Screening degrades to a visible warning on failure, and without a key nothing
changes. In the Inbox, a job that the guard rail blocks shows "Held by screening" with
the reason, and screening warnings show in its notes.

## Browser exports

- `tiktok-extract.js` — browser export for login-required posts; the server never takes TikTok cookies
- `whatsapp-extract.js` — browser export of one WhatsApp Web chat as a `library.json` file for the import section of the web **Add** dialog: links, images, and URL-free notes (imported as prompts); re-runs export only new messages, or a delta against earlier export files, or the whole chat; `node whatsapp-extract.js bookmarklet` writes `whatsapp-bookmarklet.html`, a page with the script as a bookmark button

## Followed sources

Follow a TikTok creator profile in **Settings → Followed sources** with a topic
tag. The worker lists each enabled profile on a schedule (every 6 hours by
default), reads post ids and URLs only, and queues each new post as an
ordinary capture with the topic tag on the entry. The first check after a
follow queues at most the newest 50 posts (the backfill cap); older posts in
the listing window are recorded as seen and never queued, unless you turn on
"Include older posts on the first check". A full pending-job queue can split
this first check over several cycles. The cap still bounds the total across
those cycles.

- A seen-post ledger with a unique constraint per source and post means a post
  is never queued twice, even when two listings run at the same time.
- A failed listing (private post, region block, bot challenge) shows the
  reason on the source row, keeps the last check time, marks nothing as seen,
  and retries with the same backoff as capture jobs.
- Pause stops the checks for one source; remove stops them and deletes the
  ledger. Posts already in the library stay.
- `GET /api/feed?since=<ISO time>&tag=<tag>&limit=<n>` returns the entries
  added since a timestamp across your collections, newest first, for external
  readers.
- The schedule and the cap are operator settings
  (`api/admin/follows-settings`); see [configuration.md](configuration.md).

## Main use case: share a link from the phone

```mermaid
sequenceDiagram
    participant Phone as ShareReceiverActivity
    participant Outbox as OutboxStore and DeliverWorker
    participant API as views.api_captures
    participant Services as services.accept_capture
    participant DB as SQLite models.py
    participant Worker as worker.py process_job
    participant Acq as acquisition.acquire
    participant Model as interpretation.interpret
    participant Browser as Web UI

    Phone->>Outbox: save share, state queued
    Outbox->>API: POST /api/captures with client_request_id
    API->>Services: accept_capture
    Services->>DB: Capture row plus queued Job rows, one transaction
    Services-->>API: receipt
    API-->>Outbox: 201 receipt, row delivered
    Worker->>DB: claim job, mark_running
    Worker->>Acq: acquire url into staging/job-id
    Acq-->>Worker: source dict, assets published to assets dir
    Worker->>Model: material, categories, screening key
    Note over Model: an image capture sends no labels to the model; the worker maps the reply onto an existing name when the folds match
    Model-->>Worker: validated findings JSON
    Worker->>Services: store_findings, screening gate
    Services->>DB: Entry and Contribution rows, job done
    Browser->>API: GET /api/entries, entry visible in Library
```

- **Phone** — `android/app/src/main/java/dev/clipshelf/app/ui/ShareReceiverActivity.java`
- **Outbox** — `android/.../outbox/OutboxStore.java` (rows), `outbox/OutboxPolicy.java` (limits and delivery decisions), `work/DeliverWorker.java` and `work/WorkScheduler.java` (background delivery via `androidx.work`), HTTP client `net/Api.java`
- **API** — `clipshelf/views.py` `api_captures`; a retry with the same `client_request_id` replays the receipt instead of duplicating (`services._replay`)
- **Services** — `clipshelf/services.py` `accept_capture`: validates text and URLs, resolves the destination collection, writes `Capture` plus one `Job` per URL atomically
- **Worker** — `clipshelf/worker.py` `_process_job` → `_acquire_phase` → `_transcribe_phase` → `_interpret_phase`
- **Acq** — `clipshelf/acquisition.py` `acquire`; fetchers write into `staging/job-<id>`, then `clipshelf/asset_files.py` `publish` moves finished files to `assets/`
- **Model** — `clipshelf/interpretation.py` `interpret` and `post`; the payload is untrusted material as JSON plus images, the answer is one validated findings dict (`_validated`; `_verify_urls` fetches material GitHub URLs once, after the first model call returns, `_warn_unverified_urls` maps fetch failures to warnings after it)
- **Services (publish)** — `clipshelf/services.py` `store_findings`: screening gate, tombstone check, then `clipshelf/publication.py` `contribute_link` and `publish_prompt`; job ends `done`
- **Browser** — `clipshelf/views.py` `api_entries`, shell view `views.shell`

## Life cycle

The `Job` row is the life cycle of one capture URL (`clipshelf/models.py` `Job.State`):

```mermaid
stateDiagram-v2
    [*] --> queued: capture accepted, accept_capture
    queued --> running: worker claims, mark_running
    running --> retry: attempt failed, fail with backoff
    retry --> running: retry_at due, claimed again
    running --> queued: access paused, Job.defer
    running --> done: findings published, store_findings
    running --> blocked: guardrail block, refusal, or pause at attempt cap
    queued --> blocked: collection access revoked, api_collection_member
    retry --> blocked: collection access revoked, api_collection_member
    blocked --> queued: operator retry, Job.requeue
    blocked --> running: config error cleared, worker claims again
    done --> queued: operator retry, Job.requeue
    done --> [*]
```

- **queued** — written by `services.accept_capture` (`clipshelf/services.py`); claimable when `retry_at` is due (`clipshelf/worker.py` `_claimable_jobs`)
- **running** — set by `Job.mark_running` under `select_for_update` (`clipshelf/models.py`), so two workers never take one job
- **retry** — `Job.fail` schedules backoff `min(30 * 2^(attempts-1), 3600)` seconds, at most `MAX_ATTEMPTS = 5`
- **token totals** — the worker adds each model call's usage to the job (`Job.prompt_tokens` / `Job.completion_tokens`). The job JSON reports the totals as `tokens` (`{"prompt", "completion"}`) (`clipshelf/views.py` `_job_json`)
- **running → queued** — collection or account access loss pauses the job: `_process_job` calls `Job.defer` (`clipshelf/worker.py`); each pause cycle spends one attempt, and `Job.defer` blocks at the cap (`clipshelf/models.py`)
- **blocked** — resting state via `Job.mark_blocked`; `retry_at` clears, so no retry is pending: screening guard rail (`interpretation.GuardrailBlocked`), deterministic acquisition refusal, attempts exhausted, or member revocation
- **blocked → running** — auto-resume: the worker claims a `blocked` job with error `llm-not-configured` again when the LLM is configured (`clipshelf/worker.py` `_claimable_jobs`)
- **queued/retry → blocked** — member removal blocks the member's pending jobs with `collection access revoked` in the same request (`clipshelf/views.py` `api_collection_member`)
- **done** — terminal success via `Job.mark_done`; a terminal-host URL ends `done` with interpretation `blocked` and stays metadata only
- **operator retry** — `POST /api/jobs/<id>/retry` → `views.api_job_retry` → `Job.requeue` (`clipshelf/views.py`, `clipshelf/models.py`)

The Android outbox row has its own life cycle (`android/.../outbox/OutboxPolicy.java`):

```mermaid
stateDiagram-v2
    [*] --> queued: share saved, OutboxStore.insert
    queued --> delivered: 2xx with matching receipt, markDelivered
    queued --> rejected: permanent 4xx, OutboxPolicy.decide
    queued --> paused: 401 or 403, auth paused
    queued --> pausedMismatch: receipt or identity mismatch, markPaused
    paused --> queued: healthy session, resetAuthPaused
    delivered --> [*]
```

- **queued / delivered / rejected / paused / pausedMismatch** — `STATE_QUEUED` … `STATE_PAUSED_MISMATCH` in `android/app/src/main/java/dev/clipshelf/app/outbox/OutboxPolicy.java`
- **Delivery decision** — `OutboxPolicy.decide` maps the HTTP status: 2xx delivers, 401/403 pauses auth, a fixed 4xx set rejects, everything else retries later
- **Limits** — `OutboxPolicy`: 500 rows, 8 MiB total share text, 32768 UTF-8 bytes and 50 URLs per share; a full outbox rejects new shares and never evicts rows (`outboxFull`)
- **pausedMismatch rows stay paused** — `OutboxStore.markPaused` sets them, `resetAuthPaused` resumes only `STATE_PAUSED` (`android/.../outbox/OutboxStore.java`)

The Android outbox holds at most 500 rows and 8 MiB of UTF-8 share text across
all accounts on the phone. One share may hold at most 32768 UTF-8 bytes and 50
URLs. A full outbox rejects new shares and never evicts stored rows; delivered
rows count until you clear them, and paused or rejected rows can be deleted.
Android OS backup and device-to-device transfer are off
(`android:allowBackup="false"` plus the exclude-all `data_extraction_rules.xml`
and `backup_rules.xml`), so undelivered shares remain on this phone only.

## Accounts and invitations

An admin issues a signup invitation (`Invitation`) for one email address with a 7-day TTL (`clipshelf/admin_views.py` `invitations`). The link opens `GET /invite/<token>` (`clipshelf/accounts.py` `invite_view`), and the signup consumes the invitation (`AccountAdapter.save_user`). A collection owner issues member invitations (`CollectionInvitation`) by email.

When an admin disables an account (`clipshelf/admin_views.py` `user_status`), two kinds of unaccepted invitations expire at once:

- The signup invitations that the account issued.
- The member invitations of the shared collections that the account owns.

A disabled, perhaps compromised, account cannot admit anyone through a link that it sent earlier. When the account is enabled again, these invitations stay expired. To admit the same person, an active admin issues a new invitation.

## Give an agent access

A personal API key gives an agent read access to your library, or with the
higher level also the right to add captures, without your password and
without a browser session. You create one in **Settings → API keys** with:

- a name,
- an access level: Read, or Read and add (Read and add also allows
  `POST /api/captures` into the selected collections),
- the collections: one or more of yours, or all of them,
- an optional expiry date.

Creating and revoking a key need your signed-in session. Creating additionally
asks for your password (recent reauthentication). The secret is shown one time
at creation and stored only as a hash. The visible prefix starts with
`clips_`, so secret scanners can find it.

The client sends `Authorization: Bearer <key>`. A key request carries no
cookie and no session token, and the server does not accept either instead
of the key.

If your reverse proxy protects clipshelf with HTTP Basic authentication,
the browser sends `Authorization: Basic ...` with each request. The server
uses only a `Bearer` header as a key attempt. It ignores every other
scheme, so your signed-in session keeps working behind the proxy.

```sh
export CLIPSHELF_KEY=clips_…        # from Settings → API keys; shown once
curl -s -H "Authorization: Bearer $CLIPSHELF_KEY" \
     "http://nas.example:8000/api/entries?q=paper&limit=10"
```

A key can reach the collection list, the entry list and search
(`/api/entries` with `q`, `kind`, `cat`, `tag`, `collection_id`, `sort`,
`limit`, `offset`), single entries, assets, and — only with Read and add —
captures. Everything else (delete, members, settings, admin, key management)
answers 403. Collections outside the key's scope answer 404, the same as
unknown ids.

The effective access is always the key's scope intersected with your current
membership. Leaving a collection ends the key's access to it at once.

Revoking a key works at once. A password change (in the app or from the
command line), a password reset, an admin recovery, a disabled account and
a restore of a backup all end the keys of that account. Re-enabling a
disabled account brings no key back. A changed password hash format or a
rotated server secret ends no key: only real credential changes do.

The per-user rate budgets apply to key requests. A valid key always works:
the failure budget never blocks it, so another client's failed attempts at
the same address cannot lock a working key out. Failed key attempts (a
malformed header, an unknown, expired, revoked or out-of-date key, a
disabled owner) are limited per address to 30 per hour; a further failed
attempt answers 429, so a client can read "try again later" instead of
"key invalid".

Failed logins are limited too: 10 per minute at one address. Both limits
use the client address that the server reports. Every client behind one
reverse proxy reports the proxy's address, so without a trusted proxy the
clients share one budget: one client can spend it and keep every user of
the proxy out. Set `CLIPSHELF_TRUSTED_PROXY` to the proxy's address (see
docs/install.md): the server then reads each client's own address from the
`X-Forwarded-For` header that the trusted proxy added.

The server honors only the address that the trusted proxy itself received
the request from, so a client cannot forge its own entry. The proxy must
add the client address to the header, as nginx's default
`proxy_add_x_forwarded_for` does, or overwrite the header with it; a
configuration that passes a client's own `X-Forwarded-For` through would
let that client name any address. One hop is honored: behind a chain, for
example a CDN in front of nginx, the honored address is the middle hop's,
and the chain's clients still share one budget.

Send the key only over HTTPS or a trusted network.

## Migrating an existing `library.json`

From the running app, an old `library.json` goes through the import section of
the **Add** dialog, like a TikTok export; entries land in the collection you pick. Media referenced
by the old library is retained only when the old `cache/` directory was copied
to `<data dir>/import-cache` on the server first; otherwise the manifest lists
what was missing.

For offline or bulk imports there is the management command:

```
python clipshelf.py import_library --user you@example.com --input library.json --cache cache --dry-run
python clipshelf.py import_library --user you@example.com --input library.json --cache cache
```

The dry run reports a manifest digest and counts, and imports nothing.
The real run imports into that account's Personal collection
only; the original files are never modified and a repeated import is a no-op.
