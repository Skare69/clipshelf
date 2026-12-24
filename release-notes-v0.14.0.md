# v0.14.0 release notes, curated

Ottr composes release notes from the commit subjects after v0.13.1.
Several subjects in that range are superseded, overstated, or meta.
When Ottr shows the v0.14.0 preview (operator presses Create release),
paste the curated notes below over the preview. The corrected invitation
wording comes from a65c4ad ("fix: narrow the invitation release notes"),
e0510a6, and 8732c62. The extract wording comes from 7ec562d. The rate
limit wording comes from 57ce97e. The restore, tab, prompt-binding, and
token bullets follow 5cc544d, 3972ebc, 1156ad7, e2547f1, and 6b24c08.
The image-text prompt bullet loosens the CLIP-260 bound. Without images the bound is
strict: it drops a prompt that the text material never held. With slide or frame images
sent, image text is on the model's word, so the bound keeps such a prompt. It still drops
a prompt that echoes an allowed_categories entry that the text material never held.

Snapshot: origin/main at d68fce4a11b48b6140ebffdac1fe3eb76eab3457.

Do not paste these preview bullets:

- dd3575c900f4f61c02e0006e93c04157cacf7d6b — superseded by e0510a6.
- ca1942bf9e9f23d97221299430c575cbf77eaf0c — superseded by 8732c62.
- b58edabeb0a3e41211c50afc5405da731a4424b2 — superseded by 8732c62.
- 1e39fd5186993946061c21ef82ca7140989089b6 — overstated. Removal
  expires live invitations to the removed collection only. Superseded
  by e0510a6.
- a2a90a0d52a068b8a741421d79d694a43384da52 — superseded by 7ec562d.
- 1ba457ce9172c9ba9a264b39ebbdd6b11d8e6264 — its prompt-bound bullet is
  superseded by the prompt-bound bullets in Bug fixes below.
- bce68c380179a7093f35e25265dd77c054bac29c,
  63a15b6cb267e34b253d6b836e85493b3b5d335c, and
  0d0d2e9938f11eb4b853250e3936b7e9a44fe961 — superseded by 57ce97e: the
  budgets count requests, not llm spend. The corrected bullet is the
  rate limit line under New limits.
- f54a9c0ab098cde18d2e0cc6d98a40c4a060205f and
  74a8cbccac51e194262a361900db4d44acdd0cdd — superseded yt-dlp bumps.
  Keep only the 2026.12.12 bump.

The preview shows "Skip refused import urls with a manifest warning"
twice (cf8414b and 7ec562d carry the same subject). The curated notes
merge it with the refusal report into one bullet. The preview also
lists release-note and gate meta bullets (the mutation floor changes
a40d643 and d06e397, the release-note fixes a65c4ad, 57ce97e, 0440830,
and 1dc5805, and the robolectric cache changes d6ee352 and 285e3d0),
the release-note commits 72a3dfaf488010e344a90224265f2486b875a449 and
2743c2deece15916fa0d1eb7cba601a65f0b343b, and the duplicate
claim-order test module drop 536f8b5. The curated notes below carry
none of them.

The notes claim no GitHub URL identity behavior. Repeated or
differently capitalized GitHub URLs were recognized as one URL in
v0.13.1 (24955dd). No commit after v0.13.1 touches the url identity
functions _url_identity and _fetch_candidates in
clipshelf/interpretation.py.

Copy everything below this line into the release editor.

---

## Bug fixes

- Keep the phone snackbar above the floating add and update buttons
- Close the send-back gaps in the extractor group-kill fix
- Kill the whole extractor process group on timeout
- Raise every phone control to a 44px touch target
- Keep wrapped tag chips' tap areas off their neighbours on touch
- Read only extracted manifest keys in the staging quota check
- Count llm-config-blocked jobs in the per-user pending-job bound
- Keep the url bound on exact material text
- Make the whatsapp export close button stop a running export
- Claim worker jobs in arrival order so the shared FIFO holds
- A backup restore now expires existing sessions, so revoked access
  cannot return through a restored session. Memberships removed and
  accounts disabled after the backup come back. Re-apply the removals
  and disables after a restore.
- Drop control-byte urls at harvest instead of failing the job
- Refuse terminal control bytes in capture urls
- Re-check the signed-in account when you return to a tab, and clear
  private data and reload if another person signed in
- Sync the lock and license set for yt-dlp 2026.12.12
- Update yt-dlp requirement from >=2026.12.6 to >=2026.12.12
- Bump gradle/actions/setup-gradle
- Update gallery-dl requirement from <2,>=1.32.21 to >=1.32.22,<2
- Bump org.json:json from 20260814 to 20261213 in /android/app
- Reserve unfinished imports in the pending-job bound
- Bound each user's pending jobs at admission
- Bound each user's retained import spool bytes
- Give short tag chips a 44px wide touch hit target on mobile
- Report refused import urls in the Add dialog import section and a
  banner. Refused and non-web urls are skipped with a manifest warning
  and listed in the report, not rejected.
- Bind legacy invitations to the account that holds their address at upgrade, and expire the rest
- Expire a removed member's live invitations to the collection for every address of their account
- Bump actions/setup-node
- Update django requirement from <6.2,>=6.1.3 to >=6.1.4,<6.2
- Update typesafe-sdk requirement from <1,>=0.7.5 to >=0.7.6,<1
- Update django-allauth requirement
- Import removed history before split links
- Include lock tests in mutation runs
- Preserve current import refusals on replay
- Reject invalid rate windows
- Cancel whatsapp export when a prompt closes
- Tell users how to continue a legacy import past the caps
- Keep one signal-yellow action on touch screens
- Show the update notice on phones and tablets
- Give phone controls 44px hit targets
- Reject non-integer llm settings values with 400
- Count Unicode code points in export URLs
- Make the card summary and prompt text selectable
- Spend the capture and import budgets only for new work
- Make the list title open details like the label card
- Bump django to 6.1.4 for the audit gate
- Compare lock pin versions canonically in lock_deps.py
- Bump the gradle wrapper to 9.9.4
- Drop server-refused urls in the extract scripts and name them in the 400
- Expire invitations a disabled admin issued before the upgrade
- Ignore unverified secondary claims during member removal
- Reduce import transaction overhead
- Reject signup invitations from inactive issuers
- Sync lock and license inventory with gallery-dl 1.32.21
- Update gallery-dl requirement from <2,>=1.32.20 to >=1.32.21,<2
- Bump the minor-and-patch group across 2 directories with 2 updates
- Keep details open after text selection
- Refuse all llm endpoint redirects
- Bound local whisper concurrency
- Serialize worker imports
- Enforce one deadline across llm transport
- Restore android lint with gradle 9.9.3
- Disable both media cap checks in over-cap asset benchmarks
- Check fetched import assets against the media caps
- Cap media items per import to bound the write lock
- Hash import assets before the commit write lock
- Stage imported items in per-item directories
- Publish a saved transcript once collection access returns
- Expire signup invitations when their issuing admin is disabled
- Refuse non-http(s) redirect targets in the llm transport
- Carry the llm transport deadline into response parsing and redirects
- Bound the llm transport error body read by the deadline
- Bound the llm transport body read by an absolute deadline
- Read admin number inputs with valueAsNumber, not parseInt
- Derive suggest and check output limits from the admin setting
- Replay the live import state when a concurrent retry wins the requeue
- Re-upload of an errored import requeues it instead of replaying the stored error
- Allow only http and https entry urls from import to app
- Make bench_import_history reproduce its cited measurement
- Cap waitress request body size at the import ceiling
- Cap legacy seen and removed urls in imports
- Match prompt text across joined line breaks in the material bound
- Keep prompts the model read from slide or frame images (image text is not OCR-verified); an image capture sends no category labels, so no foreign label can steer a prompt
- Reuse an existing category name for an image capture when the model's reply matches one after the folds, and only after the folds (case; whitespace, dashes, quotes and brackets between words; sentence punctuation at the end of a word, so a dot that starts or sits inside a word stays; one plural s off a word of at least 5 characters whose s is lower case): the model sees no labels, so the server maps the reply onto the collection's existing spelling, including a name that differs only by that plural s (Pandas against Panda, Windows against Window, Teams against Team, Sales against Sale), and a genuinely different name, also one that differs only by a symbol such as C++ against C or a short name such as CSS against CS, stays the capture's one new category

## Changes

- Keep the audit-gate regression test inside the repository
- Keep every documented pip-audit command in step with the CVE ignore
- Ignore CVE-2026-137940 in the pip-audit gate until Pillow ships a fix
- Pin the worker claim order in test_worker.py
- State the release image verification scope
- Tag the release image only after both platforms verify the pushed digest
- Note the pending-job bound upgrade gap
- Pin the missing-items reserve in the pending-job bound
- Put the release jobs behind the release environment
- Pin the six pre-existing mutation-survivor guards
- Cover the whatsapp export choice in the card tests
- Record the v0.13.1 delta mutation gate re-measurement
- Pin transcription child entry argv and stdout contract
- Align property oracles with the documented contracts
- Correct gradle and agp versions in third-party notices
- Pin wheel-filename version matching in the lock gate
- Check import refusal limits
- State that a rate window must be positive
- Correct rate limit exceptions
- Check seen history in the saved import manifest
- Pin the mutation gate survivors
- Make the worker import claim bound a required argument
- Pass the import claim bound in the refused url test
- Pin the transcription child env and the child usage gate
- Pin the extract scripts' import budgets to the services caps
- Clear the cache after member-removal tests
- Name the web process-again button
- Refresh the readme screenshot
- Describe local whisper transcription
- Drain the redirect test request once after the rebase
- Read the request before loopback transport servers answer
- Drop the staging-name workaround now that staging is linear
- Show how to see the release notice on the demo server
- Drain the request before the 302 stub reply to stop reset races
- Describe invitation expiry when an account is disabled
- Register the transport deadline regression in the runner
- Cover the missing-handler path of the entry open guard
- Correct interpretation call budget in how-it-works
- Limit import history cap claim to measured results

## New features

- Let the whatsapp export compare with earlier files or export the whole chat
- Read the six rate-limit env names into settings
- Add a whatsapp export bookmarklet with an on-page status card
- Rework the web layout and interactions from the live design review
- Add seed_demo command with demo data for ui work
- Transcribe caption-less videos locally with whisper.cpp
- Retry length-capped llm replies and record each job's prompt and completion token totals (API job data)

## New limits

- Captures, retries, imports and follow creation now run under per-user
  request rate limits (HTTP 429): 30, 20, 10 and 10 per hour by default.
  Each user also holds at most 5000 pending jobs. Retained import spool
  files cap at 1 GiB per user. A request body above the import ceiling
  answers HTTP 413.

## Upgrade notes

- An invalid rate-limit value now stops the server at boot with a
  configuration error. The llm output-token default moved from 2000 to
  4000 (admin setting, 500-8000). A reply that hits the limit retries
  once with a limit up to 8000, which can raise model cost. The image
  now ships the pinned Whisper ggml-small.bin model for local
  transcription.
