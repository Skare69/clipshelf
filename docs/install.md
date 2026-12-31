# Install clipshelf

README.md holds the short version. This file holds the full instructions.

## Run it locally

```
python3.13 -m venv .venv && .venv/bin/python -m pip install --require-hashes -r requirements.lock
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=./data .venv/bin/python clipshelf.py serve 127.0.0.1:8000   # shell 1
CLIPSHELF_DEBUG=1 CLIPSHELF_DATA_DIR=./data .venv/bin/python clipshelf.py worker                 # shell 2
```

Open the URL and complete the setup wizard — it creates the first
administrator. If an administrator locks themselves out, `bootstrap_admin
--email you@example.com` remains the CLI recovery path and prints a single-use
link. In development mail goes to the console; production needs a real SMTP
relay (`CLIPSHELF_SMTP_*`) for invitations and password recovery. Send a test
message with `python clipshelf.py sendtestemail you@example.com`.

## Deploy on the NAS

Each release builds the image once for linux/amd64 and linux/arm64, pushes it
to GHCR without tags, and runs the release checks against that exact digest —
linux/amd64 natively, linux/arm64 under QEMU emulation. Only when both
platforms pass does CI tag the verified digest three ways: `latest`, the
version `X.Y.Z` and the raw release tag `vX.Y.Z`, for example
`ghcr.io/skare69/clipshelf:latest`. A failed check leaves the image untagged,
so a release tag never serves bytes the checks did not exercise. The run
summary in the Actions tab records the verified digest next to the published
one. A manual workflow_dispatch run publishes only `X.Y.Z` and `vX.Y.Z`, so it
never moves `latest`. The signed Android APK is attached to each
[release](https://github.com/Skare69/clipshelf/releases) — there is no app
store, you sideload it. The API can change between releases: since v0.11.0,
`/api/entries` returns the stored description as `desc` and the
interpretation summary as the new `summary` field, so a v0.10.0 app on a
v0.11.0 server shows the stored description where it showed the summary
before — update the app to v0.11.0 or later.

Android APK versions come from the release tag: `versionName` is the tag
without its `v`, and `versionCode` is `major*1_000_000 + minor*1_000 + patch`
so later tags always sort above earlier installs. An untagged commit takes the
nearest reachable `vX.Y.Z` tag; `-PversionName=X.Y.Z` overrides it, and the
build fails only when neither gives a valid version (for example a clone
without tags).

```
cp deploy/clipshelf.env.example .env      # fill in image, UID/GID, data dir, port
docker compose up -d
```

The container migrates itself on start; open the web UI and complete the setup
wizard to create the first administrator. Behind a reverse proxy that changes
the scheme or hostname (Tailscale Serve, Caddy, a NAS ingress), set
`CLIPSHELF_ORIGIN` to the proxied URL before the first visit — the setup wizard
checks the browser's Origin header and refuses the form until it matches.
When the proxy terminates TLS (the origin starts with `https://`), also set
`CLIPSHELF_TRUSTED_PROXY` to the proxy's address as the app sees the connecting
peer. The address the app sees depends on where the proxy runs. A proxy on
the host arrives from the compose network gateway, for example `172.18.0.1`;
read it with
`docker network inspect clipshelf_default --format '{{(index .IPAM.Config 0).Gateway}}'`.
Docker assigns the gateway when it creates the network, so the address can
change when the network is created again. When the proxy runs on the same
computer as compose, also set `CLIPSHELF_PORT=127.0.0.1:8000` in `.env`.
Point the proxy's upstream at `http://127.0.0.1:8000`, because the machine's
LAN address then refuses connections. Run `docker compose up -d` again after
the edit: compose reads `.env` only when `up` starts the stack. compose puts
the value in front of the container port, so Docker binds the published port
to host loopback. On Docker Engine 28.0.0 and newer, hosts on the same LAN
segment cannot reach a loopback-bound port. Older versions can still expose
the port to the LAN, so the host firewall must block it too. Processes on
the Docker host itself can still connect. Without the binding, a direct
client that Docker shows with the gateway address counts as the trusted
proxy. It can then set `X-Forwarded-For` and `X-Forwarded-Proto`, choose its
address for the per-address limits, and skip the https redirect.
A proxy on another machine arrives from that machine's own LAN address:
Docker forwards those packets with the real source address kept, not with the
gateway. A proxy container on the same
compose network connects from its own network address. `127.0.0.1` applies
only when the app runs outside a container and the proxy forwards to host
loopback. The app then honors `X-Forwarded-Proto` from that one peer, so
requests through the proxy keep their https scheme. A request from a peer
that the variable does not name redirects forever. The log then shows one
warning per peer address, with the address the app saw, up to a cap of 256
addresses. Check a warned address against the proxy addresses in the list
above before you change the variable. Set the variable to the proxy's own
address only. Never set it to a visitor's address. A named visitor could
then set the request scheme, and the real proxy would loop. With an https
origin and no trusted proxy,
`clipshelf.py serve` refuses to start instead of answering every page with a
redirect to itself.
`docker compose --profile ops run --rm verify` optionally re-checks the SQLite
WAL/synchronous settings. The
image runs as an unprivileged UID/GID you choose, mounts one local dataset, and
publishes the web port on the LAN — reaching it remotely is your tailnet's job,
not the app's.

## Release authorization

A release starts in one of two ways: Ottr pushes a `v*` tag, or an account
runs `android-release` or `docker-publish` from the Actions tab. By GitHub's
default, every account with write access to the repository can do both. The
shared `wait-ci` gate then holds the run until `ci.yml` is green on the same
commit on `main`. The `signed-apk` job in android-release and the `publish`
job in docker-publish use the `release` environment. An approval gates the
signed APK build and the release tags; the build job pushes an untagged
digest before approval.

Apply the release policy once, as the repository owner:

1. Add required reviewers to the `release` environment: Settings →
   Environments → release. Each signed APK build and each image publish then
   waits for an approval before it starts. Until this step, the two release
   jobs run as before, with no approval wait.
2. Store the four CLIPSHELF_RELEASE_* secrets as environment secrets of
   `release` and delete the repository copies. Repository secrets reach every
   workflow in the repository. Environment secrets reach only the jobs that
   name `release`, and step 1 makes those jobs wait for an approval.
3. Restrict who can start a release: Settings → Actions → Policies. An actor
   allowlist for the two release workflows separates who writes code from
   who releases. Limiting repository write access works too.
4. Restrict who can create release tags: Settings → Rules → Rulesets. Add a
   tag ruleset for `v*` that allows creation to trusted roles only.
5. Restrict write access to the GHCR image: open the image page → Package
   settings. GHCR has no immutable-tag option. A version tag such as `1.0.0`
   stays overwritable, so package write restriction is the available control.

Approve a waiting release promptly. `attach-apk` waits 40 minutes for the
release object, and Ottr creates that object only after the image publishes.
