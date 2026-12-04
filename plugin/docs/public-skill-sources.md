# Public Relax skill discovery candidate

This candidate fills the gap between publishing public skills and actually discovering them. It does not modify the installed 1.39.1 runtime, older frozen experiment owners or their historical evidence. Acceptance requires its own private CPU regression and nonauthor source review.

The independent `Timothy-kira/relax-agent` community library is not the official redai-studio/Relax implementation. The reader currently supports only this explicitly requested public source, not every marketplace or arbitrary private repository. Register an explicit source name and branch locally; this performs no network request or installation:

```text
kaggle-cli topics public-source-add --json '{"source":"relax-public","repo":"Timothy-kira/relax-agent","branch":"main"}'
kaggle-cli topics refresh --json '{"subscription":"relax-public","event":"workflow-start"}'
kaggle-cli topics recommend --json '{"query":"transport deadline","environment":{"python":"3.13"},"hardware":["cpu"],"limit":3}'
```

The single existing topic index gains a `sources` projection. Private subscriptions and local audited revisions retain their existing records; there is no second experiment tree or competing skill registry. Source identities cannot silently replace another source/private-subscription name. The repository's actual public visibility and stable ID, exact branch commit and Git blob witnesses are checked. Metadata is associated with that immutable commit rather than a moving branch alone.

## Summary discovery and paging

Automatic workflow refresh reserves its attempt durably before starting a short-lived child process. The existing owner gives that child an eight-second wall-clock budget, including DNS and streaming, then kills and waits for it if necessary. No topic transaction lock is held while waiting for the child. With no configured source or an offline inspection, no child or provider request is created. The child reads the directory listing and at most four small `relax-source.json` witnesses, with additional three-second socket timeouts and bounded responses. Public reads use existing environment/file credentials or anonymous access and never launch the GitHub CLI/keyring fallback. It never scans every `SKILL.md` body. Up to GitHub's bounded 1,000 directory entries are represented, so a not-yet-read witness is visible by name rather than falsely treated as nonexistent.

The automatic parent's reservation waits at most 50 ms and stays inside the remaining wall-clock budget. Its final state write is nonblocking. A competing store writer returns `lock_busy` before spawning or `pending_finalize` after a child stops; it cannot add the store's ordinary 30-second wait to the monitor. A durable `read_pending` ticket still suppresses another immediate worker even if finalization could not acquire the lock. Ordinary store callers retain their existing 30-second default and 120-second stale policy.

The snapshot records `commit`, `metadata_cursor`, `metadata_pending`, `partial`, actual witness attempts and read outcome. Successful partial scans continue on the next existing workflow event without waiting a day. Previously verified unchanged directory witnesses are reused. On a weak-network failure, partial progress and the failed attempt timestamp remain on disk; the next restart/event does not reset the budget or immediately repeat the failure. Ordinary freshness checks resume after 24 hours. A new known source commit has its own persisted attempted-change identity, preventing the same change event from bypassing that backoff repeatedly.

An individual malformed or missing witness does not block later valid directories. Its exact commit/directory SHA, failure, attempt count and retry time remain in that row; the cursor advances and the next workflow can continue other pending entries. Each unchanged failed directory has at most two automatic attempts, at least 24 hours apart. Exhausted failures remain visible and keep the catalogue incomplete, but are skipped until their directory Git identity changes. Transport/auth/rate-limit failures stop that event's remaining reads and retain the global freshness backoff. A restart does not erase either budget, and no old selected pin is deleted to make a scan appear complete.

The parent stores a unique attempt before spawning. The child checkpoints each directory's attempt before its network request, and saves successful summaries incrementally. Killing a blocked child therefore retains the previous partial snapshot, the current attempt/cursor and backoff; restarting does not create another immediate read. The network child exits rather than becoming a resident watcher. Explicit `topics refresh` and on-demand body reads remain user-requested operations with admission/socket bounds, not this automatic child-process watchdog.

Only child checkpoint/finalize locks carry its PID and exact attempt nonce. After kill/wait confirms that child exited, the parent may remove that child's leftover O_EXCL lock only when PID, nonce, file identity and bytes still match its captured witness. Foreign, unknown, changed and wrong-attempt locks are retained; there is no general unlock command. Cached/not-due rows do not each rewrite the index: checkpoints occur initially, around an actual witness request and once finally, with a regression measuring real writes for a large cached directory.

If the directory listing reaches GitHub's 1,000-entry endpoint limit, `directory_limit_reached` stays true and `catalogue_complete` stays false: absence outside that bounded listing is unknown. The reader completes pending witnesses within the known list but does not repeatedly poll an unsupported next page. A larger library needs a narrower source layout or an explicitly supported manifest/tree adapter; that extension is not claimed here.

New renderer-v2 public proposals include bounded title/topic/tags/conditions/environment/hardware summaries in their native witness. Old renderer-v1 proposals and receipts still reconstruct through their original renderer; regression coverage checks this compatibility. Old witnesses without a summary are explicitly `legacy_witness_without_summary`. The reader does not fabricate applicability or download their whole bodies to fill the gap.

## Real event callers

The candidate has actual calls in the existing production paths:

- Kaggle `kernel_run_hook.observe` starts its main log follower and publishes its watching state before invoking bounded `workflow-start` refresh.
- `run_resume.watch` acquires its recovery-owner lock and reads its durable main state before invoking bounded `task-resume` refresh.
- `experiment_run_review` performs an offline `review-completed` freshness inspection; it does not make a new network request while recording review.
- Successful public publication/readback only marks the exact `source-changed` commit in the existing index. A later existing observer/recovery worker consumes it. Reconciliation does not start a second watcher.

Only an explicitly registered public source is considered; no configured source means no provider call. Events consider at most one source per invocation, oldest attempt first. No model polls GitHub. Declaration, tree consideration and recommendation remain offline. The 24-hour gate means "check when the next supported workflow event arrives after the gate," not "an installed scheduler runs every day." No undocumented Codex SessionStart/reload capability is assumed. Old frozen runners do not gain these calls retroactively.

## On-demand body and local review

```text
kaggle-cli topics public-source-read --json '{"source":"relax-public","public_name":"relax-topic-bounded-transport"}'
kaggle-cli topics public-source-read --json '{"source":"relax-public","public_name":"relax-topic-bounded-transport","offline":true}'
```

The selected exact commit's body, native witness and public audit must agree with their Git/SHA256 witnesses. Repository visibility/identity is rechecked before a new body download. The cache is limited to 16 selected skills and three 64-KiB files per skill, approximately 3 MiB, and reads are bounded too. Body downloads use a separate nonblocking cache lock, so they do not hold the topic transaction lock over network I/O. Offline cache misses fail explicitly. Capacity exhaustion returns `cache_full`; it never deletes old selected evidence to make space. Changed commits do not rewrite or delete historical pins.

Public metadata and bodies are **unreviewed reference material**. Recommendation exposes `unreviewed_public_metadata`, `review_required` and fixed commit/hash. Already audited applicable local experience ranks first; incompatible local experience cannot override a potentially applicable alternative. K-Dense remains a supplementary cached method source. Directory summaries are assertions, not authenticated human review or proof of method correctness.

Reading returns `candidate_evidence` of kind `public-skill`. An agent must prepare a sanitized local experience with method, limits, conditions and that exact evidence, then use the existing `candidate` → `audit` → explicit `select` flow. The local audit records that the method was not independently reexecuted. Until selection, even an audited public-derived candidate stays out of normal audited recall and native export. No downloaded command runs and no skill installs automatically. Private package imports can preserve this evidence shape without claiming the recipient reran the original method.

The provider-isolated regressions cover actual directory projection, multi-event cursor progress, failed-attempt persistence, offline ranking, on-demand/cache integrity, visibility loss, immutable old evidence, source-change backoff, real observer/recovery entrypoints, offline review completion, bounded HTTP reads and renderer-v1/v2 compatibility. They do not establish a live public library lookup, real second-user authorization or current-chat native skill discovery until separately observed.
