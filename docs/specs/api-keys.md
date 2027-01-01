# Spec: personal API keys

Task CLIP-354. A signed-in user creates an API key in Settings and gives it
to an agent. The agent reads (or, with a higher level, adds captures to) the
collections the user selected, without the user's password and without a
login session. No new dependency: Django, `hashlib` and `secrets` are enough.

## Behavior

- Model `clipshelf.models.ApiKey` (migration `0012_apikey`): `user`,
  `name` (1-100 chars), `key_hash` (unique SHA-256 hex of the raw secret),
  `bound_session_version` (migration `0013_apikey_bound_session_version`:
  the owner's session_version of the key's creation moment; the migration
  backfilled pre-0013 keys with their owner's counter as of the deploy,
  so no working key died at upgrade), `prefix` (the first 14 characters,
  for recognition), `access`
  (`read` default / `read_add`), `all_collections` (bool, default True),
  `collections` (M2M, used when `all_collections` is False), `created_at`,
  `last_used_at` (null until first use), `expires_on` (optional date). The
  raw secret is never stored; `clips_` + `secrets.token_urlsafe(32)`
  (256 bits) so secret scanners can find the prefix.
- Endpoints (cookie session only, `@api` wrapper, CSRF unchanged):
  - `GET /api/keys` — list own keys: id, name, prefix, access,
    all_collections, collections, created_at, last_used_at, expires_on,
    plus a top-level `today` (the server's local date, the same clock
    the auth gate compares `expires_on` against; the panel uses it for
    the expiry floor and the Expired badge). The panel loads the list
    when it opens and after a create or a revoke; when Settings stays
    open past the server's midnight, the floor and the badge are one
    load old, the create form refuses a past date with a clear message,
    and an expired key does not work. Never the hash, never the secret.
  - `POST /api/keys` — create. Body: name, access, all_collections,
    collection_ids (when not all; a null counts as absent), optional
    expires_on `YYYY-MM-DD`,
    optional reauth_password. Needs recent reauthentication
    (`accounts.require_reauth`, the admin-API contract: 403
    `reauthentication_required` first, then reauth_password). 201 returns
    `{key, secret}`; the secret is shown one time.
  - `DELETE /api/keys/<uuid>` — revoke: delete the row at once; the next
    request fails with 401. Unknown id: 404.
- Authentication: `Authorization: Bearer <key>` on any request. Only the
  `Bearer` scheme (case-insensitive, one shared helper for the auth and
  CSRF gates) enters the key path. A key request uses no cookie and no
  session token, and never falls back to either. Invalid, expired,
  revoked, stale or unknown key: 401 `unauthenticated`. Stale means the
  stored `bound_session_version` no longer matches the owner's current
  `session_version`. That counter moves on a real credential change (the
  `set_password` path: the app's forms, the reset flow,
  `clipshelf.py changepassword`), an admin recovery, a disable or a
  restore — and a bump that lands between authentication and the create
  insert leaves the stored value behind, so the key refuses from its
  first use on. Django's transparent password hash upgrades and a
  `SECRET_KEY` rotation with fallbacks move nothing and cannot end a key.
  A missing counter (null) refuses too — fail closed. A permitted key on
  a route outside the allowlist (or below its access level): 403
  `forbidden`. Neither answer reveals whether a collection or an entry
  exists. Collection B and an unknown id both answer 404. An
  `Authorization` header naming another scheme — a reverse proxy's
  forwarded `Basic` credentials, for example — is not a key attempt: the
  header is ignored, the cookie or session-token path decides, and the
  same-site checks apply.
- Allowlist (deny by default; `accounts.API_KEY_ALLOWLIST`, keyed by the
  resolved view-function name and method): `GET api_collections`,
  `api_entries`, `api_entry`, `api_asset` need `read`; `POST api_captures`
  needs `read_add`. A test walks every URL pattern and proves each route off
  the list refuses a key. No key can delete, manage members, change
  settings, manage keys, or reach an admin route, also with an admin owner.
- Collection scope: the effective access is the key's stored scope
  intersected with the owner's live membership, enforced in
  `services.accessible_collections(user, api_key=None)` and the entry and
  asset lookups — not re-implemented per view. A lost membership ends the
  access at once. Key captures (`accept_capture(..., api_key=...)`) never
  fall back to another collection: a destination outside the scope answers
  404, like a read of a collection the key does not cover.
- Rate limits: the per-user budgets (capture POST, retry, import, follow,
  invite, tag suggestion) apply to key requests unchanged, because the
  budget keys on the owner. Failed key attempts (malformed header, unknown,
  expired, revoked, stale binding, disabled owner, unverified owner) spend
  a per-address budget, `accounts.API_KEY_FAIL_RATE = "30/h"` (allauth per-IP rate, GETs
  count). The key lookup runs first, so a valid key request never spends
  the budget. Only a failed attempt spends it. A further failed attempt
  over an exhausted budget answers 429.
- `last_used_at` updates on every allowlisted key request.
- Lifecycle: account disable (admin `user_status`) deletes the account's
  keys; a password reset or change (allauth `password_reset` /
  `password_changed` signals) deletes them; admin recovery
  (`POST /api/admin/users/<id>/recover`) bumps `session_version` and
  deletes them, whether or not anyone completes the reset link;
  `restore` deletes every `clipshelf_apikey` row in the staged copy,
  like `django_session`. Re-enabling an account does not bring keys back.
  The binding is the safety net, not the deletes: when a password change
  saves but its notification mail fails (the signal never fires), when a
  direct change (`clipshelf.py changepassword`) skips the signals, or
  when a create races an account disable, the moved counter still answers
  401. The deletes stay: they revoke what the counter cannot reach — a
  key with no binding yet (a backup from before the binding existed) and
  a signal fired without a counter move — and they drop the rows from
  Settings.
- Logging: the raw secret never reaches access logs, errors, job records or
  the browser console. A test captures all log records around a successful
  and a failed key request and asserts the secret is absent.

## Boundaries and error cases

- A header naming the `Bearer` scheme is a key attempt even when malformed
  (no credential, extra parts): 401, never an exception; property-tested
  over arbitrary strings. A header naming another scheme (`Basic`,
  `Digest`, a bare scheme word) is not a key attempt: it is ignored, it
  never spends the fail budget, and it never bypasses the same-site
  checks.
- `POST /api/keys` validation: `name` a string of 1-100 characters,
  `access` in choices, `collection_ids` cannot accompany an explicit
  `all_collections: true` (400 otherwise) — the panel sends both fields
  with `all_collections: false`, and a request that omits
  `all_collections` with an empty `collection_ids` keeps the
  all-collections default — every named collection must be one the
  owner can access — an unknown, foreign, or partly foreign list
  answers 400 and stores no row — and `expires_on` must be exactly
  `YYYY-MM-DD` and today or later (400 otherwise).
- `GET /api/keys` names, per key, only the scoped collections the owner
  can still access; a collection the owner left is no longer named.
- A disabled or unverified owner, an expired or revoked key: 401.
- Unknown key id on revoke: 404. Revoke of another user's key: 404.

## Acceptance checks

- A read key for collection A lists and searches A, opens an entry and its
  asset, and gets 404 for collection B and for an unknown id.
- A read key gets 403 for `POST /api/captures`; a `read_add` key captures
  into A and gets 404 for B.
- Refusals for delete, members, settings, admin and key routes, also with
  an admin owner.
- After revoke, expiry, account disable, password change, restore, and
  removal from the collection, the next request fails.
- The real password-change form with a raising mail backend answers 500,
  saves the password, runs no delete, and the old key still gets 401.
- After `POST /api/admin/users/<id>/recover` the key row is gone and the
  key gets 401, without completing the reset link.
- A create request whose owner is disabled after authentication and
  enabled again returns 201, and the returned key gets 401.
- A direct password change (`set_password`, the `changepassword` command
  path) ends the key with no signal and no delete.
- A key created through `POST /api/keys` authenticates at once.
- A transparent password-hash upgrade (`check_password` on an outdated
  hash) moves no counter and keeps the key working; so does the create
  request's own reauthentication upgrade.
- A `SECRET_KEY` rotation with `SECRET_KEY_FALLBACKS` keeps keys working.
- Setting an existing account's password through `create_admin` ends its
  keys (the save carries the counter bump).
- The 0013 backfill: a legacy null-binding key keeps working after the
  migration and dies on the first later real credential change.
- The stored row holds no secret; a log capture of a full request and of a
  failed request holds no secret.
- Existing browser and Android sign-in behave as before (the Android app
  sends `X-Session-Token` and no `Authorization` header).
- The header parser property: for an unauthenticated client, any malformed
  header gives 401 and never an exception.
- A cookie-authenticated request carrying a proxy's `Authorization: Basic
  ...` header answers 200 like the same request without the header; an
  unsafe cross-origin request with that header answers 403; `Bearer
  <invalid>` with a valid cookie answers 401; a Basic header never spends
  the per-address fail budget.

## Non-goals

OAuth, an MCP server, webhooks, instance-wide keys, per-tag permissions,
API keys in the Android app, per-address environment configuration of the
fail budget (a module constant, documented in the user docs).

## Detailed Implementation Plan

- `clipshelf/models.py`: `ApiKey` + `new_secret` / `hash_secret`;
  `bound_session_version` (the creation-moment owner session_version);
  `User.set_password` bumps `session_version` on a real credential
  change, never on Django's transparent hash upgrades.
- `clipshelf/migrations/0012_apikey.py`: schema.
- `clipshelf/migrations/0013_apikey_bound_session_version.py`: the
  binding column plus the per-owner backfill (each existing key binds to
  its owner's current counter).
- `clipshelf/accounts.py`: `parse_bearer_header`, `_is_bearer_auth`,
  `_api_key_user`,
  `API_KEY_ALLOWLIST`, `_api_key_route_allowed`, `require_reauth` (moved
  from `admin_views._require_reauth`), `api_auth` sets `request.api_key`,
  `api_guard` enforces the allowlist + `last_used_at`, `api_csrf` skips the
  cookie-origin checks when a Bearer `Authorization` header is present (a
  form or a no-cors fetch cannot set a custom header; the key must still
  validate; a non-Bearer header — cached Basic credentials, for example —
  skips nothing). One shared helper names the Bearer path for both gates.
- `clipshelf/services.py`: `accessible_collections`, `can_write`,
  `destination_for`, `accept_capture` take `api_key=None`.
- `clipshelf/views.py`: scope the allowlisted reads, key endpoints, routes.
- `clipshelf/admin_views.py`: disable deletes keys; `require_reauth` import.
- `clipshelf/project/signals.py`: password signals delete keys.
- `clipshelf/management/commands/restore.py`: wipe `clipshelf_apikey`.
- `clipshelf/static/clipshelf/panels.js`: Settings "API keys" panel
  (create/list/revoke, one-time secret display), per DESIGN.md and
  ACCESSIBILITY.md.
- `docs/how-it-works.md`: "Give an agent access".
- Tests: `test_library.py` (access, deny walk, lifecycle, logging),
  `test_properties.py` (bearer parser), `test_restore.py` (keys wiped).
