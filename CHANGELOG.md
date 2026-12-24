# Changelog

Notable changes to argus-herald. Versions come from git tags via `hatch-vcs`.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- The review UI renders a link (a draft's, a handoff's, a logged post's, the dashboard's) as an `href`
  only when it is `http(s)://`; a feed's `javascript:` link is no longer clickable.
- Mastodon engagement checks every address a post's host resolves to and samples it only when all are
  public, so a public name that resolves to this machine or the LAN (`127.0.0.1.nip.io`) is not fetched. The
  request goes to the address that was checked, so a second DNS answer can't redirect it. This needs `httpx`, now
  a dependency, and ignores proxy settings from the environment.
- A GPU lease naming an IPv4-mapped link-local node (`[::ffff:169.254.169.254]`) is refused on every
  supported Python.
- Drafting with a remote model scrubs the instructions as well as the facts: an audience's `description` and
  `tone` from the config no longer reach it with private text in them.
- The privacy gate catches an ENS name that ends a sentence or sits in Markdown emphasis (`_name.eth_`); the
  full stop or underscore used to hide it. A LAN hostname, home path, local IPv6 address or `UTC+5` in `_…_`
  is caught too.
- The privacy gate also catches an ENS subname (`pay.name.eth`) and a name in a public gateway's host
  (`name.eth.limo`, `name.eth.link`). A hit on a LAN host or Windows path covers the whole host and the user name,
  so a scrub leaves no part behind. A hit accepted earlier on such a draft has to be accepted again.
- Drafting with a remote model scrubs release notes before cutting them to length, so a private value across the
  cut isn't sent in part. A draft that repeats a scrub placeholder such as `[name]` is refused.
- A GPU lease naming a node by a LAN name is refused unless the name resolves only to this machine or a private
  network (`metadata.google.internal` passed before).
- A websocket from a foreign Host is closed with code 1008 instead of being sent an HTTP response.

### Changed

- CI calls argus-ci v1.5.0 and runs the tests in four processes (`test-workers: 4`), so a PR waits less for them.
- Requires argus-cortex 0.23 (`>=0.23.0,<0.24`, also for the `gpu` extra); CI runs argus-ci v1.4.0. The digest page
  write and mint's image digest use cortex's `fs.write_atomic` and `hashing.sha256_file` instead of local copies.

### Fixed

- A scheduled draft that can't be sent (no publisher, or no privacy gate) raises one "Scheduled post needs
  you" alert per reason and slot, not one every 30 seconds until its grace period ends. So does one the privacy
  gate or its attachments refuse. The reason is shown as the draft's error, the approver's note is kept, and it is
  still tried again within the grace period. A missed slot names that reason instead of blaming the watcher.
- Editing a logged post whose kind is no longer offered keeps that kind instead of changing it to the first one.
- Two approvals at once (the UI and the CLI) no longer take the same schedule slot.
- One GitHub release or feed item that can't be drafted is reported and tried again on the next poll; the
  rest of the poll (other repos, feeds, mint, digests) still runs. A feed item that can never be a post (no text,
  a link that isn't https) is reported once. A release one destination can't take leaves no drafts for the others.
- A stored link that isn't `http(s)://` shows as plain text in the review UI, not as an empty link.
- Assisted drafting doesn't call the model when the link and hashtags leave fewer than 80 characters.
- The engagement and daily collect throttles recover from an unreadable or future "last run" time, and an
  engagement run that raises (or can't open `metrics.sqlite`) is retried after 10 minutes, not on every watcher pass.
- Cloudflare site traffic for a week that reaches the query's 5000-row limit is fetched a day at a time;
  a single day still at the limit is named in the summary as undercounted.

## [0.6.0] - 2026-12-18

### Added

- Drafting with a local model (`drafting.backend: openai_compatible`) takes an argus-cortex GPU lease
  for each model call, so argus-iris can place it, queue it behind a person's work and make room for
  the model. The committed `gpu-tenant.yaml` declares the `draft` kind (batch priority, not
  preemptible). Off until `ARGUS_GPU_COORDINATOR` is set. A grant on another node moves the call
  there, still only to this machine or the LAN; a refused or timed-out lease falls back to the
  template. The `anthropic` and template backends take no lease.

- A `v*` tag creates its GitHub Release after the version is on PyPI. The notes are this file's section
  for that version, and the wheel and sdist are attached. A tag with no section fails the job instead of
  publishing an empty Release. `v0.4.0` had none; it was added by hand.
- dev.to articles logged with `log-broadcast --platform devto` (or `dev.to`) get engagement samples at the
  usual checkpoints. Reactions are likes and comments are replies, from dev.to's public article API.
  Page views are impressions, and only when `DEVTO_API_KEY` is set; a refused key drops the views and
  nothing else. `dev.to` and `devto` are one platform, labelled "dev.to" on the dashboard. Reddit posts
  stay on the timeline without engagement.

### Changed

- Requires argus-cortex 0.22 (`>=0.22.0,<0.23`; was `>=0.14,<0.15` in 0.5.0). Since argus-cortex 0.16,
  mint's address is `ARGUS_MINT_URL` from herald's own environment, and when that is unset, the Argus
  suite file. `ARGUS_MINT_URL=off` (or `none`) means mint is not configured, whatever the suite file says.
  Tokens (platforms, `ARGUS_MINT_POSTER_TOKEN`, the UI token) are still read only from herald's
  environment.
  `COMPOSE_FILE=compose.yaml:compose.suite.yaml` mounts the suite file.
- The README is split into guides under `docs/` so the handbook can import them, and it links the
  package page, the docs and the demo.
- The PyPI page lists keywords and a link to the Argus suite.
- CI also runs the tests on Python 3.13.

### Fixed

- A publish that may already have reached the platform (a timeout, a dropped connection, a 5xx, or an
  answer that could not be read) says the post may be out, and to check before publishing again. A 4xx
  keeps the plain error.
- One failed Mastodon status or dev.to article is skipped and tried again next run; samples already
  collected are kept. A views list cut off at dev.to's 1000-article page cap is reported instead of
  looking complete. An engagement run with errors is retried after 10 minutes, not an hour.
- Rebuilding a digest or headline checks the draft is still the text that was read, so an edit, approval
  or withdrawal during the model call is left as it is.
- One tracked project's PyPI lookup failing on the network is a note. The other projects are still checked.
- `HttpClient` opens only `http` and `https` URLs.
- A pre-release tag no longer moves the GHCR `latest` image. `latest` moves only for a final `vX.Y.Z`.

## [0.5.0] - 2026-11-23

Site traffic is stored per hostname, GitHub traffic collection continues when one repo refuses the
token, and the review UI, privacy gate and digest queue are hardened. Herald depends on argus-cortex 0.14.

### Added

- Site traffic keeps the hostname. Cloudflare reports every hostname of a zone under one site tag.
  `site_traffic` is keyed by date, host and path, so `/` on two subdomains stays two rows. An existing
  `metrics.sqlite` is rebuilt on open; old rows are kept with a blank host. The dashboard's daily visits
  line still sums every host.

### Changed

- argus-cortex 0.14 is required. Text digests use `argus_cortex.hashing.sha256_hex` and timestamps use
  `argus_cortex.timestamps.utc_now_iso`. Stored hashes and timestamps do not change.
- Package names are normalised with `packaging.utils.canonicalize_name`.

### Fixed

- GitHub traffic survives a repo the token can't read. A 403 or 404 on one repo is skipped and named;
  the rest are collected. A rate-limit 403 or 429 stops the run and is reported as a rate limit.
- Addresses in `100.64.0.0/10` (Tailscale and CGNAT) count as private in the privacy gate.
- An unknown review-UI action is refused instead of approving the draft. The session cookie depends on
  `ARGUS_HERALD_UI_TOKEN`. With no `ARGUS_HERALD_UI_SECRET`, a secret is generated once and kept beside
  the state database, so a restart no longer signs everyone out.
- A failed digest build is retried on the next poll. Pending digest drafts whose releases were all
  excluded are withdrawn. Regenerating no longer overwrites an edit made while the model was drafting.
- `\#tag` in the deny-list denies a hashtag. A byte-order mark no longer hides the first term. Blank
  terms are ignored.
- Only a clip's picture and sound are kept; a play-once GIF stays play-once. A `~` in `store.path` and
  `ARGUS_HERALD_STORE` is expanded.

**Upgrading:** `pip install -U argus-herald`. The first open migrates `site_traffic` to include the host.
Review UI sessions are signed out once, because the cookie key now includes the UI token.

## [0.4.1] - 2026-11-20

### Fixed

- When a report to mint waits on something a person must fix (a missing or rejected
  `ARGUS_MINT_POSTER_TOKEN`, or a 403 or 5xx from mint), the poll reports the cause and exits 1, and
  `confirm` names the cause. Mint being out of reach stays quiet.
- If a poll created a teaser's drafts but stopped before attaching the image, the next poll attaches it.
- Changing `sources.mint.project` no longer drafts a backlog. The baseline is kept per project filter,
  so the other project's already-approved teasers are not drafted.
- When a confirmed teaser draft no longer has its mint image, `confirm` says so, instead of asking for
  a URL that is already recorded.

**Upgrading:** `pip install -U argus-herald`. If `sources.mint.project` is set, the first poll after
upgrading takes a new baseline and drafts nothing: teasers approved in mint between the last poll on
0.4.0 and that first poll are not drafted.

## [0.4.0] - 2026-11-20

### Added

- argus-mint is a source. Each poll pulls approved teasers (`GET /posts/ready`). A teaser that is new,
  current and not yet posted becomes one pending draft per image-capable destination, with mint's PNG
  and its reviewed alt text. Once the post is live, the report is queued and sent
  (`POST /drafts/{id}/posted`) on confirm and on each poll. Herald pulls; mint never pushes.

### Removed

- **Breaking:** the pip-release names, kept through 0.3 with a warning. Gone: the `pip-release` command,
  `PIP_RELEASE_*` variables, the `.pip-release/` data directory and the deny-list fallback that read it,
  the `pip_release` import name and the `pip_release` plugin group. The README's upgrade table says
  what to rename.

## [0.3.0] - 2026-11-19

### Added

- Clip registry: `argus-herald clips` records what each demo clip shows and the commit it was recorded
  against, with CSV import and export. Attach one to a draft with `media add <draft> --clip <id>`.
- Clip freshness: a clip is flagged when its demo has changed since it was recorded. Only front-end
  files count as a UI change, and `clips.ignore_paths` leaves out tests, docs and config. A clip whose
  recorded commit isn't on the deploy branch is flagged for a check.
- Clip performance: each clip's posts are rated per platform against the account's own last 30 days.
  Posts under a day old are left out.
- The dashboard's Clips panel shows every clip's status, freshness and performance.
- `promote` finds a release that is only on GitHub.

### Fixed

- Two audit passes: paths fail closed, loops and reads are bounded, and bad input no longer stops a run.

**Upgrading:** `pip install -U argus-herald`. The pip-release names still work in 0.3.0 and still log a
warning. They are removed in 0.4.0.

## [0.2.0] - 2026-11-16

The first release under this name. argus-herald (formerly pip-release) watches PyPI and GitHub
Releases, drafts an announcement per platform, and publishes nothing until a person approves it.

### Added

- A review queue in a local web UI, or from the shell: edit, approve, schedule, publish. Discord and
  Telegram post through their APIs; X becomes an "Open in X" link with the text filled in, and Patreon
  a ready-to-paste post.
- A privacy gate. Approving and publishing are refused while a draft contains a private address, path
  or deny-listed term, and while the deny-list itself is missing.
- Drafting from templates, or with a local model (any OpenAI-compatible endpoint) or Claude.
- Weekly digests, scheduling, media with alt text, and posts that aren't releases.
- A dashboard: PyPI downloads, GitHub traffic and stars, followers and per-post engagement, with
  releases and posts marked on the same timeline, plus CSV export.

**Upgrading from pip-release:** `pip install argus-herald`. The old names keep working until 0.3, each
with a warning that names its replacement.
