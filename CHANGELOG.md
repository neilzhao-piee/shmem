# Changelog

Notable changes per release. shmem adheres to semantic versioning; the protocol
itself evolves only through explicit `PROTOCOL.md` revisions.

## [0.11.8] - 2026-12-24

The "as few memory-system failures as possible" release: every layer of the
2026-12 failure set got a countermeasure that runs unattended.

### Added
- **`.githooks/pre-commit` runs `make test`.** Both 0.11.5 and 0.11.6 were
  committed while their suites were RED (a `make test | grep ... && git commit`
  chain hides the test exit code). Set with `git config core.hooksPath .githooks`.
- **Fact family cap in the summariser** (`SHMEM_FACT_FAMILY_MAX`, default 5):
  seen_facts catches exact repeats; batch prompts generate PARAPHRASED
  regurgitation (the DVR banner in several languages). Once >=5 near-identical
  family lines (normalized 48-char prefix, latin+CJK) are journalled, further
  members are capped and logged.
- **Path-grounding audit** (`shmem/audit.py`, `tools/path-audit.py`): every
  absolute path claimed in journal/facts is checked against the disk; report
  written to `.audit/`, advisory only (never rewrites memory). Motivation: the
  2026-12 translation batch claimed 20 target files, 16 never existed.
- **Summariser canary** (`tools/canary.py`): a fixed synthetic transcript with
  known bait (harness banner, shell echo, chatter) and known facts goes through
  the real fact gate (and optionally the real model). The DVR-banner-as-fact
  class of regression is caught the day it appears, not after 141 polluted
  journal lines.
- **health.py grew six end-to-end checks**: recency of newest auto-summary
  (>2d WARN, >4d FAIL — the queue-starvation class), backlog shape (unexamined
  sessions inside 48h > 2 run-caps), DSH AGENTS.md injection freshness, digest
  purity (a fact line repeated across newest blocks = boilerplate is back),
  path audit freshness/count, canary freshness/result. DIGEST's health line and
  every agent reading the injected block now see content-level breakage too.

## [0.11.7] - 2026-12-24

### Fixed
- **Cross-block fact dedup in the journal.** Batch subagents share their prompt
  boilerplate, and each session reported the same "facts" as its own block — one
  translation batch produced 24 near-identical blocks in 2026-12, and their shared
  line occupied the top of the injected digest. `main()` now seeds a set of every
  fact line any journal already carries: fact lines already known are dropped, a
  block whose facts are ALL known writes nothing, and within one run a new fact is
  written once (the 2nd..Nth batch sessions become quiet no-ops). The 24 existing
  blocks were merged into one accurate fleet-journal entry (target paths verified
  against disk — 16 of the 20 claimed paths never existed on disk).

## [0.11.6] - 2026-12-24

### Fixed
- **Harness banners injected as pseudo user messages no longer pollute summaries.**
  DSH's vision-replay ("DVR") banner — `[DVR image-history format: stable-v2]` — is
  present in EVERY DSH session transcript, and the summariser model happily reported
  it as durable fact #1: 141 identical junk bullets in one month's journal, with the
  injected digest top-3 dominated by near-empty blocks. The banner is now filtered as
  noise at transcript assembly (both adapters), and the fact gate rejects
  model-paraphrased versions of it in any language ("…格式为 stable-v2…"). Existing
  polluted lines were surgically removed from the fleet journal (blocks left empty
  after the removal were dropped).

## [0.11.5] - 2026-12-23

### Fixed
- **The summarizer no longer starves recent sessions behind the backlog.** `dsh_sessions()`
  yielded in glob (session-UUID) order while the per-run cap treated that order as a
  queue. On the fleet host 470/942 session files had never even been looked at, and the
  journal — and every injected "recent activity" block built from it — stayed pinned to
  sessions days or weeks old while the agents worked daily. That reads to the user as
  "the agent has forgotten recent memory". dsh sessions are now yielded
  **newest-activity-first**, matching what `hermes_sessions()` already did.
- **Sources share the cap.** The main loop drained dsh completely before touching
  hermes, so a long dsh queue alone could consume every slot; the two sources now
  interleave round-robin. A source that throws at enumeration time is logged and
  skipped instead of aborting the run.
- **`make-digest.sh` and `update-agents-block.sh` now pick the newest blocks by the
  date in their header, not by append position.** With the queue newest-first, the
  LAST blocks a run appends are its OLDEST sessions — tail-N of file order dropped
  the fresh blocks entirely and led the injected "recent activity" with the run's
  stalest leftovers. (Same root perception, second layer: the journal was right,
  the display layer read it backwards.)

### Changed
- `MAX_SESSIONS_PER_RUN` and `MAX_OUTPUT_BYTES` are overridable via
  `SHMEM_MAX_SESSIONS_PER_RUN` / `SHMEM_MAX_OUTPUT_BYTES` (defaults unchanged: 12 / 4000).
  The fleet unit raises them to 40 / 16000 so a whole day of sessions fits one run.

## [0.11.4] - 2026-12-22

### Fixed
- **`shmem health`'s git check no longer reads a quiet tree as a guard refusal.** The old
  rule (`dirty > 0` AND `last commit > 6h` ⇒ refused) misfired whenever a tree simply had
  no writers — overnight nobody edited, the timer correctly commits nothing for hours, and
  a probe landing in the seconds between an agent's write and the next timer tick sees a
  fresh dirty file. On the fleet host this fired every morning at 05:3x with
  `dirty 1 | last commit 397 min ago` while the sync journal showed a clean all-night run.
  The check now keys on **dirty age** — how long the dirty paths themselves have sat
  untouched (`gitback.status()` gained `dirty_age`, with parent-dir mtime as the fallback
  for deletions): a fresh dirty file is OK ("writes await the next timer tick"), a dirty
  file untouched for over 2 hours is the real refused/guard-or-dead-timer alarm. The old
  6h heuristic survives only as the fallback when dirty age is unmeasurable. Regression
  test covers the quiet-night shape (7h-old commit + fresh write ⇒ OK) and the stuck
  shape (3h-untouched dirty ⇒ WARN).

## [0.11.3] - 2026-12-15

### Fixed
- **The pre-commit guard now validates the repository being committed.** `guard --staged`
  anchors to `git rev-parse --show-toplevel`; an inherited `SHMEM_ROOT` pointing at a
  different memory tree can no longer make the hook inspect that other tree's index (this
  also made `make test` fail under the Makefile's exported `SHMEM_ROOT`). Regression test
  added.
- **Inbox staleness no longer goes blind on appends or per-message queues.** The stale
  check scans `inbox/TO-<agent>/*.md` as well as legacy `inbox/TO-<agent>.md`, and judges
  age by the filename date, the oldest dated section heading, and mtime — appending a fresh
  section to a legacy file can no longer mask an old unread message. `shmem health`'s
  `files` check now uses the same detector (previously it only looked at top-level files).
- **Summarizer fallback sessions are retried automatically.** A fallback to keyword
  extraction records the session in `.summarize-retry.json` instead of leaving the
  low-quality block permanent; a later run retries it once the model is back, without
  appending duplicate fallback blocks, and drops the retry after
  `SUMMARIZE_FALLBACK_RETRIES` (default 3) attempts.
- **Recall feedback nudge.** `shmem health` WARNs when a 30-day window has >20 searches
  and zero `useful/useless` verdicts, so the feedback loop cannot silently sit unused.

### Changed
- The hermes `pre_llm_call` integration hook delivers pending inbox messages: it injects
  every un-ACKed message (per-message queue or legacy single file) into the session
  context, archives it to the journal under the protocol lock, and deletes the inbox file
  (delivery = ACK).

## [0.11.2] - 2026-12-11

### Fixed
- **URL hubs no longer corrupt** (`Path()` collapses the `//` out of a URL): the
  first remote-hub init created a junk bare repo named `https:/...` on disk and a
  collapsed `origin` URL. `init_hub` now treats any `://` hub as remote (the repo
  must exist on the host — `init` never creates it there), and `init_backstore`
  compares/adds the raw URL.
- **Guard shape prefixes match at a real token start** — `\b` was not enough (the
  hyphen inside `helpdesk-sk-legacy-...` IS a regex boundary; seen as a production
  false positive on a FILENAME). Now a lookbehind forbids a preceding word char
  or hyphen; both filename variants pinned in tests.
- `shmem health` gains a `git` check: WARN when the backstore is not pushed
  (hub unreachable / refused), when the tree is behind (the sync timer is not
  pulling), or when a tree with the timer on stays dirty >6h (a commit is being
  refused — most likely the guard). Single-host trees report "no backstore".

### Notes
- Production rollout on the fleet tree 2026-12-11: hub = private GitHub repo,
  second copy = NAS Gitea via the existing mirror timer; 3 real leaked
  credentials found and redacted by the new guard at first seed (a journal
  auto-summary had written an OpenRouter key into its own title).

## [0.11.1] - 2026-12-11

### Fixed
- **History guard no longer blocks prose** (found at the first production seed: six
  hits, all honest operational prose — `token = 82.5/85.1` battery percentages,
  `token=按人权限` documentation text). A false positive in the pre-commit guard blocks
  a whole tree forever, so history now uses its own rule (`history_hit`):
  credential-FILE values verbatim, credential SHAPES (provider prefixes, JWTs,
  private keys), and assignment values that look machine-made (≥12 chars of
  `[A-Za-z0-9+/=_-]`, mixing letters and digits). Prose-shaped values pass.
  A new test pins both directions.
- `*.sha` machine-local snapshot markers are git-ignored (they were seed-tracked).

## [0.11.0] - 2026-12-11

### Added
- **Git backstore / multi-host sync** (roadmap item 19): `tools/shmem-git.py` —
  hub-and-spoke (`init` / `sync` / `status` / `guard-install`), a `.gitignore` covering
  all derived state (including `DIGEST.md`: every host regenerates its own, and
  tracking it guarantees cross-host conflicts on a machine-generated file),
  `journal/* merge=union` so two hosts appending the same month never collide, and a
  `facts/` conflict that STOPS the sync — rebase aborted, tree left clean, divergence
  visible in `status` — because two machines disagreeing about current truth deserves
  a human. The secret guard becomes a pre-commit check against staged blobs (history
  is forever; a committed value cannot be scrubbed by editing the file later), and a
  refused sync clears the index again so a later hookless `git commit` cannot smuggle
  the staged value in. `units/shmem-git-sync.{service,timer}` + `make install-units
  SHMEM_GIT_HUB=...`; wiring guide in `docs/MULTI-HOST.md`. PROTOCOL.md gains the
  history rules: derived like the index, secrets never enter it, conflicts routed by
  channel shape.

## [0.10.0] - 2026-12-11

### Added
- **Read audit** (`.index/audit.jsonl`): one line per query — who/when/query/hits/
  injected chars/top path, never the returned text (ai-memory-mcp's rule); secret-shaped
  queries are counted but redacted; size-based rotation, one old generation kept
  (`SHMEM_AUDIT_MAX_BYTES`, default 1 MiB). Identity recorded via `--agent` / `SHMEM_AGENT`.
- **Verdict feedback**: every search result now carries a stable `ref` (content-hash
  prefix, same identity trick as `emb_cache`); `--feedback <ref> useful|useless|clear`
  or the MCP `memory_feedback` tool records whether a chunk actually helped. One verdict
  per (chunk, agent). Ranking: capped multiplier `1 + 0.15 × clamp(net, ±3)` (agentbrain's
  anti-compounding cap) applied to the BM25/vector scores before fusion; exact no-op while
  no verdict matches, so eval recall and the deterministic-tie tests are untouched.
- **Recall ledger**: `--ledger [--days N]` / MCP `memory_ledger` — searches, zero-hit
  share, injected chars, usefulness rate, and memory-eternal's retirement hint (usefulness
  below 0.6 over 5+ verdicts → shrink the injection or turn recall off).
- MCP read face grows to `memory_search / memory_stats / memory_feedback / memory_ledger`
  (verdicts write only the DERIVED index — markdown still needs `--allow-write`).
- eval: +2 probes (a second gw lexical probe, a second honesty negative).

## [0.9.0] - 2026-11-26

### Changed
- **The vector layer is now on whenever an embedding endpoint is configured**
  (it used to require `--vector` on every call). Endpoint discovery: env vars
  or a tree-local `.embed.json` (`{"base_url", "model"}`, non-secret; env wins),
  so the plain agent commands injected via AGENTS.md reach the fused path
  without carrying env vars. Force off with `--no-vector` or `SHMEM_VECTOR=0`;
  the eval harness now pins `--no-vector` so published recall stays reproducible.
- **Embeddings are content-addressed** (schema v2: `emb_cache(hash)` keyed by
  the sha256 of the embedded text + `docs.chash`): vectors belong to texts,
  not to rowids. A journal append reuses every old chunk's vector and pays
  only its new chunks; a full rebuild survives entirely on the cache. Old
  (v1) index files are wiped, not migrated — derived state, protocol-sanctioned.
- Query-time embedding is bounded: at most `SHMEM_EMBED_QUERY_MAX` (4) new
  embeds per query (cache hits are free), embed calls fast-fail at
  `SHMEM_EMBED_TIMEOUT` (10 s) into BM25 — a loaded or down embed host can no
  longer block searches (the fleet's standing warning about the embed host).
- The daily pipeline should end with a full re-index (`memory-search.py
  --full`); the units template documents the step, and it is the vector
  freshness owner — query-time embedding is only the budget-capped fallback.

### Fixed
- `open_db` pins `PRAGMA temp_store=MEMORY`. Root cause of the
  "flaky fts5 corruption" that quarantined the production index on
  2026-11-26: sqlite's fts5 bulk-delete spills a sorted rowid list to a temp
  file past ~1000 rows, and on hosts with broken temp-directory resolution
  (measured: python 3.12 / libsqlite3 3.46.1 here) every DELETE/DROP on a
  large fts table dies with "unable to open database file" and can abort a
  rebuild mid-transaction. Reproduced minimally at 1500 rows; the threshold
  is why it looked flaky.

### Measured
- Production rollout (1032 chunks, Qwen3-Embedding-4B on 192.168.1.21:8085):
  old vectors migrated in place (1034 rows -> 1010 unique hashes, zero
  re-embeds); full rebuild 23 s with 5 new embeds (vs ~75 min cold); plain
  agent query incl. its own query-embed 0.57 s; both eval arms 21/21 with the
  negative probe correctly empty. Ranking (measured earlier same day, floor
  + Qwen3 instruct prefix): top-1 13/21 -> 15/21, mean rank 1.75 -> 1.45.

## [0.8.0] - 2026-11-26

### Fixed
- **The vector build no longer starves search** (`shmem/search.py`).
  Production incident 2026-11-26: `index_file` made the per-chunk HTTP embed
  call INSIDE the open sqlite write transaction, so a `--full --vector` build
  of the real tree (1032 chunks, ~75 min on a CPU-only embed host) held the
  writer lock across ~1000 network round-trips — concurrent searches were
  starved (prod eval measured 1/21 mid-build). Embedding now happens before
  any db write for that file, and `sync()`/`rebuild()` commit per file
  (rebuild also publishes the wipe before the slow part).
- **Summarizer state commits per session** (`shmem/summarize.py`, ROADMAP
  item 20). A timeout-killed run had appended 12 journal blocks but persisted
  no markers (state was saved once at run end); the next pass re-summarized
  everything and model non-determinism made the near-duplicates miss the
  exact-text dedup — 8 duplicate blocks removed by hand. Every marker advance
  now goes through `mark_done()`, saving immediately; the journal block is
  written BEFORE the marker, so the worst remaining race is one session.
  `save_state()` became an atomic tmp+rename — truncated json from a
  mid-write kill used to load as `{}` and re-summarize the world, exactly
  the disaster the per-session save exists to prevent. Test pins the resume:
  a run killed between sessions must leave the finished session's block AND
  marker on disk, and the resume may not ask the model about it again.

### Changed
- `eval/run.sh` gains `SHMEM_VECTOR=1` to pass `--vector` at query time —
  the A/B command recorded in docs/ROADMAP.md could not actually enable
  fusion without it (fusion is a query-time flag, not an index-time one).

### Measured
- Vector layer A/B closed (ROADMAP item 18): an embeddings endpoint DOES
  exist — `192.168.1.21:8085`, llama.cpp Qwen3-Embedding-4B-Q8_0, live since
  2026-11-06 and documented in the fleet's own facts; the earlier claim here
  that "no embeddings endpoint exists on this network" was a bad probe, and
  the lesson is recorded: check the fleet facts before raw port-scanning.
  Full prod A/B (1032 chunks embedded): recall 21/21 in BOTH arms — BM25
  already saturates the real query set — ranking improves (top-1 13/21 →
  14/21, mean rank 1.75 → 1.45), but the negative probe regresses under
  fusion (vector_recall has no similarity floor). No recall gain to flip on:
  **vector default stays OFF**, now backed by measurement. If ever enabled:
  add a cosine floor to `vector_recall` and feed the embed env vars into the
  daily digest re-index (a vector-less sync silently drops embeds).

## [0.7.0] - 2026-11-26

### Fixed
- **Quiet guard now covers every adapter** (`shmem/summarize.py`). Production
  evidence: each backfill pass re-summarized 8–11 sessions — the hermes
  adapter's state marker was a bare message-id counter, so `SHMEM_QUIET_SECONDS`
  silently never applied to it (only `mtime`-prefixed markers are guarded).
  The adapter contract now requires each marker to lead with the last-activity
  epoch, `marker_equivalent()` migrates the 75 existing bare-id production
  states without spending a second model call, and `units/README.md` explains
  why "run until processed=0" cannot converge on a live host.

### Changed — protocol
- **`facts/<area>/<entry>.md` splits are formal protocol** (`PROTOCOL.md`).
  The pattern that fixed the 100 KB fleet.md incident is now written down: one
  entry per file when a topic outgrows one file, the index file keeps routing,
  and INDEX.md must name the area. The `examples/` tree mirrors the production
  shape (fleet.md = index table, `machines/<host>.md` = fact files), so the CI
  eval gates area routing itself: recall 25/25 (two new routing queries).
- **Digest truncation is visible** (`tools/make-digest.sh`). Every byte-budget
  cut now prints a marker line (`[…truncated — see INDEX.md]` for the head,
  journal pointers for activity/snapshots) instead of silently producing a
  digest that reads complete. `make-digest` also maps *any* facts/ subdirectory
  generically — the old code hardcoded the one production area.

### Measured
- Vector layer (off by default, unchanged): production eval without embeddings
  21/21; the with-vector arm is blocked on infrastructure — no embeddings
  endpoint exists on this network (probed 2026-11-26). The exact A/B command
  is recorded in docs/ROADMAP.md; the default flips only on a measured gain.

## [0.6.0] - 2026-11-26

### Added
- `shmem health` (`shmem/health.py`, `tools/health-check.py`): the daily pipeline
  self-inspects — model endpoint configured *and* live, last summarizer run,
  journal/digest freshness, inbox backlog — each an actionable line with a
  non-zero exit code. A one-line verdict is embedded as **line 2 of DIGEST.md**
  and mirrored into AGENTS.md, so agents reading "recent activity" can never
  miss a broken pipeline (a silent model-config failure had been invisible for
  weeks on this repo's own host).
- `integrations/dsh/update-agents-block.sh`: regenerates a `SHMEM MIRROR` block
  in a harness-visible AGENTS.md (protocol summary + three newest auto-summaries
  + health line) after every summarizer run. Opt out with a `shmem-mirror:
  disabled` line in that file.
- Production eval corpus: `eval/queries.shmem.tsv` — 21 ground-truth queries
  against the real fleet memory tree, run with
  `QUERIES=eval/queries.shmem.tsv ROOT=/root/shared-memory bash eval/run.sh`.
  The synthetic `examples/` suite stays the CI gate; this measures real recall.
- **The summarizer titles its sessions.** The model must emit
  `TOPIC: <≤10 words, the session's own language>` as line 1; `split_topic`
  extracts it (fullwidth colon, stray-line tolerant), falling back to the old
  session title but through `clean_title` — one line, capped at 100 chars.
  Before this, sub-agent sessions echoed whole task prompts into headings, and
  every digest and mirror inherited the noise.
- Noise gates widened: `NOISE_PREFIX` gained the working-directory boilerplate
  notice, and `clean_facts` now filters noise bullets even when the model
  re-echoes them. One class of harness boilerplate had contributed five
  identically-titled junk blocks to the production journal.
- The production memory tree grew `facts/<area>/` subdirectories
  (`facts/machines/`, one file per machine; fleet.md 100 KB → 17 KB index +
  pointers). `md_files()`/`sync()` already covered subdirectories via rglob —
  no index change was needed, which is the design working as intended.

### Fixed
- The digest facts map silently lost its tail: `head_budget` cut at a line
  boundary in alphabetical file order, so everything after `infra.md` vanished
  from DIGEST.md. The map now caps each file at 4 sections and prints a
  collapsed `machines/` overview first, where the budget cap cannot reach it.
- Eval negative probes could contaminate themselves: a maintenance-journal
  entry that *named* the probe string got indexed, and "gibberish must return
  nothing" then hit its own maintenance record. `eval/run.sh` now reports a
  negative probe as a miss when any of its tokens exists in the corpus under
  test — the lesson is pinned in code, not folklore.

## [0.5.0] - 2026-11-17

### Added
- Packaging (ROADMAP P4): `pyproject.toml` with **zero runtime dependencies** and a
  `shmem` console script (`shmem search|index|stats|serve|summarize|digest|version`).
  The version is single-sourced: setuptools reads it dynamically from
  `shmem.__version__`, and `shmem version` reports the installed distribution's
  metadata through `importlib.metadata`, falling back to the source literal in a
  git clone. CI now builds a venv, runs `pip install -e .` and exercises the
  console script, so the install door is tested rather than assumed.
- Tests now fail if `pyproject.toml` grows a runtime dependency or duplicates the
  version — the zero-dependency invariant is protocol-level, not a preference.

### Fixed
- A misconfigured summarizer endpoint is no longer silent. `SUMMARIZE_MODEL_URL` pointing
  at a base URL (`http://host:8080/v1` instead of `…/v1/chat/completions`) made every
  nightly run fall back to keyword extraction while still reporting success — the log said
  `fallback(HTTPError)`. The run now logs the HTTP status (`fallback(HTTPError 404)`) and,
  once per run, states outright that the configured URL is not a completions endpoint.
  `config.example.env` now says the URL must include the path, with an example.

### Changed
- The implementation moved from `tools/*.py` into a `shmem/` package
  (`shmem/search.py`, `shmem/summarize.py`, `shmem/cli.py`). `tools/memory-search.py`
  and `tools/summarize-sessions.py` are **compat shims**: every path PROTOCOL.md,
  the Makefile, the units and the integrations name keeps working, including memory
  trees that symlink those files. `make new` copies both directories now.
- `shmem summarize` refuses unknown arguments instead of running. It is a write tool
  configured entirely by environment; a stray `--help` used to launch a real
  summarization pass against the live memory tree — which happened, and the
  keyword-fallback output it wrote had to be rolled back.

## [0.4.0] - 2026-11-16

### Added
- CI: Python matrix 3.9 / 3.11 / 3.13 (matching the declared minimum),
  `shellcheck -S warning` over every shell script.
- `make install-units` refuses to install a user-scope timer when the user manager is
  unreachable or lingering is off, and says what to do instead. The old behaviour was a
  silent success followed by a timer that never fired (the failure mode this repo's own
  host hit).
- `--stats` reports inbox files older than three days as `stale_inbox` — an unread
  message is a delivery failure, and until now nothing made a stalled queue visible.
- `units/README.md`: user-scope vs system-scope vs launchd, how to prove it fired.

### Changed (protocol)
- **Inbox is a queue of files, not one file per recipient.** Each message is written as
  its own file under `inbox/TO-<agent>/<YYYY-MM-DD>-<slug>.md`; nothing in an inbox is
  ever edited or overwritten, and a correction is a new message. A single file per
  recipient is last-writer-wins, and the message that disappears is precisely the unread
  one — observed in production. Legacy `inbox/TO-<agent>.md` files are still read and
  cleared the same way. Enforced by `inbox_write`, pinned by tests, specified in
  `PROTOCOL.md` (channel 3) and both READMEs.

## [0.3.2] - 2026-11-16

### Fixed
- **Summarizer process chatter**: transcript echoes (`assistant: …`,
  `[model changed: …]`), echoed shell commands and agent progress talk
  ("report delivered…") are now refused by one shared gate (`fact_ok`) that both
  the model path and the keyword fallback pass through — the old fallback wrote
  raw transcript lines straight into the journal.

### Changed
- `make-digest.sh`: the 5 newest auto-summaries are taken **across** journal
  files (was 5 per file — an old month could crowd out new activity); the newest
  private-memory snapshot wins with an older-file fallback; every cut is at a
  line boundary (no split CJK glyphs); section budgets reserve the tail, so a fat
  `INDEX.md` can no longer consume the whole 9 KB and silently drop activity and
  snapshots.
- READMEs: dropped the stale "~750 lines" claim; tool tables document the new
  digest and summarizer gates.

### Added
- `__version__` as the single source of truth; the MCP handshake reports it (was
  stuck at `0.1.0`).

## [0.3.1] - 2026-11-16

### Fixed
- **Search no longer returns deleted files**: `sync()` prunes index rows for
  markdown that vanished or was renamed. Ghost results pointing at nonexistent
  paths are worse than a cache miss.
- **No more unclosed sqlite connections** on any CLI or MCP path; CI now runs the
  suite and the example searches under `-W error::ResourceWarning` so leaks fail
  the gate instead of printing a warning nobody reads.
- **Concurrent first searches no longer die** with `database is locked`:
  `open_db()` sets `busy_timeout=5000` and WAL. The index stays disposable.

## [0.3.0] - 2026-11-13

Cross-month fallback & complete snapshot slice (DSh integration):

- `update-agents-block.sh` walks earlier `journal/*.md` files when the current
  month has no private-memory snapshot yet; the `(no snapshot yet)` placeholder
  only appears when no journal holds one.
- The injected slice keeps the opening of **every** memory entry (was: first six
  lines only, hiding stale facts below entry 2), drops `§` separators and code
  fences, and stops at the closing fence or the next journal heading.
- Units template documents the optional `snapshot -> digest -> agents-block`
  chain; `SHMEM_QUIET_SECONDS` documented in `config.example.env` and both READMEs.

## [0.2.0] - 2026-10-26

Journal hygiene:

- **Quiet-session guard**: sessions written to within the last 10 minutes are
  skipped without advancing their marker, so a still-growing session is
  summarized once after it settles (`SHMEM_QUIET_SECONDS`, default 600).
- **Dedup**: a fact block identical to one already in the journal is never
  re-appended.

Both are protocol rules enforced by the reference implementation.

## [0.1.0] - 2026-10-23

First public release: protocol (`PROTOCOL.md`) + zero-dependency reference
implementation.

- Three write channels: `facts/` (rewrite), `journal/` (append-only under
  `flock`), `inbox/` (delivery).
- FTS5 search with CJK bigram tokenizer, secret guard, MCP stdio face.
- Daily session summarizer with model/keyword fallback.
- Per-agent injection integrations (DSH, hermes), systemd user timer.
- Eval recall harness (23 pairs, 100% CI gate) + stdlib unit tests.
- Opt-in MCP write tools enforcing the three channels (`--allow-write`); the
  default face stays read-only.
