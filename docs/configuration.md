# Configuration and hardening

Nothing is required beyond image, UID/GID, data dir and port. The secret key is
generated into the data directory on first start. Once SMTP is configured, set
`CLIPSHELF_ORIGIN` to the URL users open (e.g. `http://nas.example:8000`):
account mail never builds links from the request's Host header, so without it
confirmation, reset and signup mails carry path-only links, and
`clipshelf.py check` warns. `CLIPSHELF_ALLOWED_HOSTS`
defaults to `*` because the expected deployment is a LAN with remote access
behind a VPN. API CSRF protection is off by default, like Jellyfin and the
*arr services; the browser forms (setup wizard, sign-in, sign-up, sign-out)
always check their CSRF token, and other cookie
mutations stay protected by `SameSite=Lax` sessions
regardless. Setting `CLIPSHELF_CSRF=1` turns CSRF verification on and then
requires `CLIPSHELF_ORIGIN` or a concrete `CLIPSHELF_ALLOWED_HOSTS`. Setting
`CLIPSHELF_ORIGIN` to an `https://` URL additionally enables the HTTPS
redirect, HSTS and secure cookies — set it only when a TLS ingress actually
terminates in front of the app. Name the ingress in `CLIPSHELF_TRUSTED_PROXY`
(one IP address, matched exactly against the peer that connects to the app):
the server then honors `X-Forwarded-Proto` from that peer, so proxied requests
keep their https scheme while every direct plain-HTTP request still redirects
to https. Anything other than one IP address stops the boot with an error that
names the variable, and `clipshelf.py serve` refuses to start while an https
origin has no trusted proxy. Behind such an ingress, set both variables before
you open the setup wizard. Without the origin, the wizard's CSRF check sees an
`https://` Origin on a plain-HTTP request and answers 403. Wildcard hosts
permit DNS rebinding; narrow them by setting `CLIPSHELF_ALLOWED_HOSTS`.

## Import ceiling

`CLIPSHELF_MAX_IMPORT_BYTES` sets the import upload ceiling in bytes. The
default is `33554432` (32 MiB); `deploy/clipshelf.env.example` lists the
variable. The web server refuses a request body larger than this ceiling plus
1 MiB of multipart overhead with `413` before the request reaches Django, so
one request cannot buffer more than that bound into a temp file. Raise the
ceiling only together with the memory headroom for one import (see
[operations.md](operations.md)).

`CLIPSHELF_MAX_IMPORT_STAGING_BYTES` bounds the total size of spooled upload
JSON (`staging/import-<hex>.json`) that one user may retain. The default is
`1073741824` (1 GiB); `deploy/clipshelf.env.example` lists the variable.
Without this bound, one member can retain 10 uploads/hour x 32 MiB x 30 days
= about 225 GiB of spool JSON inside the 30-day retention window. At
admission the server deletes the user's oldest finished spools (done or
error) until the new upload fits. A request that still does not fit answers
`429` with a detail that names the quota setting and its value. The quota
covers only the spooled upload JSON, not job staging directories or import
media directories.

`CLIPSHELF_IMPORT_BUDGET_BYTES` bounds the media bytes one import may stage
there (see [operations.md](operations.md)). The default is `2147483648`
(2 GiB); `deploy/clipshelf.env.example` lists the variable. The import's
budget charges every media byte it fetches, decodes, or adopts; the file
that would cross the allowance is discarded whole, and the remaining media
items of that import fail with a warning instead of storing more bytes.

## Rate limits

Six POST endpoints use per-user rate limits. Five limit requests that can
use the operator's LLM key (see [operations.md](operations.md#llm-request-rate-limits)).
The collection invitation endpoint queues mail, not model work. Each limit
uses an environment variable with a rate string `count/period/user`. The
period is one of `s`, `m`, `h`, `d`, for example `30/h/user`:

| Variable | Default | Spends one count per |
| --- | --- | --- |
| `CLIPSHELF_CAPTURE_RATE` | `30/h/user` | new capture request |
| `CLIPSHELF_JOB_RETRY_RATE` | `20/h/user` | "Try again" press |
| `CLIPSHELF_IMPORT_RATE` | `10/h/user` | new or requeued import request |
| `CLIPSHELF_FOLLOW_RATE` | `10/h/user` | follow create POST |
| `CLIPSHELF_COLLECTION_INVITE_RATE` | `20/h/user` | collection member invite |
| `CLIPSHELF_SUGGEST_TAGS_RATE` | `3/m/user` | tag suggestion |

A replay of an already accepted capture or import does not spend a count.
A request to requeue a failed import spends one count.

The period can start with a number, for example `1.5h`. The window must be
longer than zero seconds. A zero window lets every request pass. The server
refuses to start with a zero window, for example `1/0s/user` or
`1/0.0h/user`.

Blank behaves as unset. An invalid value stops the boot with an error that
names the variable: the server never silently keeps the default. The counts
share the process-local cache, so like every limit in this image they are
per process and reset on restart (see
[operations.md](operations.md#llm-request-rate-limits)).

Clipshelf returns HTTP 429 when a request exceeds its limit, except for
collection invitations. A throttled invitation returns the same HTTP 202
as an invitation within the limit. Clipshelf does not create an invitation
record or send mail for a throttled invitation. HTTP 202 does not tell you
whether Clipshelf queued mail.

## CLIPSHELF_WHISPER_MODEL

`CLIPSHELF_WHISPER_MODEL` selects a local Whisper model file for videos without
captions. The image bundles the small model and sets the default path to
`/opt/whisper/ggml-small.bin`. Clipshelf never downloads a model at runtime.

For a source install, obtain a compatible whisper.cpp ggml model file, such as
`ggml-small.bin`, from the [whisper.cpp model repository](https://huggingface.co/ggerganov/whisper.cpp).
Export its absolute file path in the shell that starts the worker:

```sh
export CLIPSHELF_WHISPER_MODEL=/absolute/path/to/ggml-small.bin
```

The worker needs `ffmpeg` on `PATH`. The locked Python dependencies in
`requirements.lock` include `pywhispercpp`.

If the variable is unset, empty, or does not name a file, the worker adds this
warning: `local transcription unavailable: no Whisper model file (CLIPSHELF_WHISPER_MODEL)`.
Capture processing continues without a transcript. After setup, use **Retry**
to attempt local transcription again.

## Followed sources

Followed creator profiles are checked by the worker on a schedule. Two
instance-wide settings hold the schedule; the admin API
(`api/admin/follows-settings`, GET and POST with reauthentication) reads and
writes them:

- `poll_seconds` — seconds between checks per enabled source. Default `21600`
  (6 hours), range 300–86400.
- `backfill_cap` — posts queued by the first check of a new follow (newest
  first). Default `50`, range 1–200.

A failed check backs off with the same schedule as capture jobs, and a paused
source is never checked. See [how-it-works.md](how-it-works.md#followed-sources).

## Update check

The footer shows a link to a newer release when one is available. The check
runs by default: the server asks the GitHub API
(`api.github.com/repos/Skare69/clipshelf/releases/latest`) in the background.
The server never blocks a page for the check. A good answer stays for one
hour and stops new requests for that hour. A failed check hides the notice,
and the server waits 60 seconds before it asks again, so continued failures
can cause several requests in one hour. Prereleases and `dev` builds never
show the notice, and the server never asks about them. Set
`CLIPSHELF_UPDATE_CHECK=0` to turn the check off. Any other value also keeps
the check off: an unrecognized value never enables an outbound request.
