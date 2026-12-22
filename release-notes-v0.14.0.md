# v0.14.0 release notes, curated

Ottr composes release notes from the commit subjects after v0.13.1.
Five subjects in that range are superseded or overstated. When Ottr
shows the v0.14.0 preview (operator presses Create release), paste the
curated notes below over the preview. The corrected invitation wording
comes from a65c4ad ("fix: narrow the invitation release notes"),
e0510a6, and 8732c62. The extract wording comes from 7ec562d.

Snapshot: origin/main at baefeca54fb5c1f4cdba37037e9977d1a6b1bf20.

Do not paste these five preview bullets:

- dd3575c900f4f61c02e0006e93c04157cacf7d6b — superseded by e0510a6.
- ca1942bf9e9f23d97221299430c575cbf77eaf0c — superseded by 8732c62.
- b58edabeb0a3e41211c50afc5405da731a4424b2 — superseded by 8732c62.
- 1e39fd5186993946061c21ef82ca7140989089b6 — overstated. Removal
  expires live invitations to the removed collection only. Superseded
  by e0510a6.
- a2a90a0d52a068b8a741421d79d694a43384da52 — superseded by 7ec562d.
- 1ba457ce9172c9ba9a264b39ebbdd6b11d8e6264 — its prompt-bound bullet is
  superseded by the two prompt-bound bullets in Bug fixes below.

The preview shows "Skip refused import urls with a manifest warning"
twice: cf8414bc7d2ca9302f32ef3d25c2517426f0ca4c and
7ec562dc68e00f681017e3f739a7cfc56f06039b carry the same subject. Keep
one. The preview also lists release-note and gate meta bullets under
Changes. Trim what you do not want.

Copy everything below this line into the release editor.

---

## Bug fixes

- Reserve unfinished imports in the pending-job bound
- Bound each user's pending jobs at admission
- Bound each user's retained import spool bytes
- Give short tag chips a 44px wide touch hit target on mobile
- Skip refused import urls with a manifest warning
- Bind legacy invitations to the account that holds their address at upgrade, and expire the rest
- Expire a removed member's live invitations to the collection for every address of their account
- Update yt-dlp requirement from >=2026.10.26 to >=2026.12.6
- Bump actions/setup-node
- Update django requirement from <6.2,>=6.1.3 to >=6.1.4,<6.2
- Update yt-dlp requirement from >=2026.10.26 to >=2026.11.23
- Update typesafe-sdk requirement from <1,>=0.7.5 to >=0.7.6,<1
- Update django-allauth requirement
- Import removed history before split links
- Show import refusal details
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
- Raise the mutation gate floor to 90
- Make the card summary and prompt text selectable
- Spend the capture and import budgets only for new work
- Narrow the invitation release notes
- Make the list title open details like the label card
- Bump django to 6.1.4 for the audit gate
- Compare lock pin versions canonically in lock_deps.py
- Bump the gradle wrapper to 9.9.4
- Drop server-refused urls in the extract scripts and name them in the 400
- Correct the per-user rate limit release note
- Set the mutation gate floor to the measured score
- Expire invitations a disabled admin issued before the upgrade
- Keep the seeded robolectric cache in the turn XDG cache
- Reuse the seeded robolectric cache across turns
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
- Budget follow creation against llm spend
- Budget import uploads against llm spend
- Bound capture and retry llm spend with per-user budgets
- Replay the live import state when a concurrent retry wins the requeue
- Re-upload of an errored import requeues it instead of replaying the stored error
- Allow only http and https entry urls from import to app
- Make bench_import_history reproduce its cited measurement
- Cap waitress request body size at the import ceiling
- Cap legacy seen and removed urls in imports
- Match prompt text across joined line breaks in the material bound
- Keep prompts the model read from slide or frame images (image text is not OCR-verified)

## Changes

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
- Retry length-capped llm replies and store token usage on jobs
