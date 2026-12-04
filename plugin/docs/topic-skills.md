# Topic skills and bounded retrieval

Task history remains in its original RSI tree and `sources` evidence store. Topic experience is a separate reusable view of that history, not another experiment tree. Infrastructure/environment setup, operator optimization and hardware adaptation have separate workflow skills and separate experience files.

`kaggle-cli topics` and MCP `kaggle_topic_skills` use one local store: `~/.kaggle-agent/topic-skills`. Each exact `id@revision` has immutable `skill.json` and `SKILL.md`; `index.json` holds summaries, conditions and evidence references. Search reads summaries only, returns at most ten results, and never opens every skill body. The existing evidence-store transaction lock serializes index writes. A revision is not overwritten; identical candidates deduplicate. Default operation is local, with no upload or execution.

```text
kaggle-cli topics search --json '{"topic":"infra-environment","query":"transport timeout","environment":{"python":"3.13"},"hardware":["cpu"],"limit":3}'
kaggle-cli topics read --json '{"reference":"bounded-transport@1"}'
kaggle-cli topics candidate --json @sanitized-candidate.json
kaggle-cli topics audit --json '{"reference":"bounded-transport@1","reviewer":"independent-reviewer","findings":"Checked evidence, scope, counterexamples and privacy."}'
```

A candidate command contains `expected_revision` (zero initially) and `candidate` with exactly:

```json
{
  "id": "bounded-transport",
  "title": "Bounded transport read recovery",
  "topic": "infra-environment",
  "method": "Describe the reusable method, without executing it.",
  "root_cause": "Describe the observed cause and evidence limits.",
  "conditions": ["Only the read-only RPC tested in the attached evidence"],
  "counterexamples": ["An uncertain write must never be automatically replayed"],
  "tags": ["transport", "deadline"],
  "environment": {"python": "3.13"},
  "hardware": ["cpu"],
  "evidence": [{"kind": "source", "id": "existing-source-id", "sha256": "exact-canonical-source-record-sha256"}],
  "relations": []
}
```

The bundled workflow topics are `infra-environment`, `operator-optimization` and `hardware-adaptation`; other lowercase topic slugs use the same index without another registry. Dependency versions describe what was tested; hardware names describe required observed conditions, not promised support. All declared hardware conditions must be supplied for a context match; partial information remains unconfirmed. A relation has `kind` (`requires`, `supports`, `conflicts`, `supersedes`), `target` (exact audited `id@revision`) and a nonempty `condition`. Old relations and history remain available. Search reports `matching_declared_context`, `requires_confirmation` or `condition_mismatch`; matching versions alone never proves applicability.

Evidence reuses a stored source's canonical JSON hash, or a reviewed exact run:

```json
{"kind":"run","competition":"existing-tree","ref":"owner/notebook/7","receipt_sha256":"...","review_sha256":"..."}
```

The production review hook writes `topic-experience-request.json` beside a terminal reviewed run. It contains only the task key, exact run and receipt/review hashes, with `awaiting_sanitized_candidate`. Repeating the same review does not create another request or model call. Failed outcomes may justify a counterexample. The hook does not infer a method, turn one result into a general rule, upload logs, execute skill text, or wake another model on every restart. The existing review agent can consume this request, prepare useful sanitized candidates, then audit their evidence, limits and privacy. Unreviewed candidates remain undiscoverable through search.

Private raw logs, credentials and private absolute paths stay out of SKILL files and index entries. The common-pattern rejection is an accidental-disclosure floor, not a complete privacy or instruction-injection guarantee. Review the text before sharing. No automatic installation into the host's trusted skill catalogue is implied by saving a local experience.

## Private catalogue and reviewed imports

The catalogue is a remote projection of the same topic index, not another experiment tree. Configure the existing `archive` mapping to an explicitly authorized **private** repository first. `share` uploads only the reviewed `skill.json` content, standard `SKILL.md` and audit record as one immutable content-addressed bundle; it does not upload task logs or add collaborators. The catalogue uses Git blob witnesses and compare-and-swap updates. An uncertain mutation is reconciled through reads, never silently replayed. The review text is an assertion, not authenticated approval or a permission grant; the archive checks the actual GitHub identity and repository visibility.

```text
kaggle-cli topics share --authorize-remote-write --json '{"reference":"bounded-transport@1","repo":"owner/private-store","branch":"main"}'
kaggle-cli topics subscribe --json '{"subscription":"infra","reference":"bounded-transport@1","repo":"owner/private-store","branch":"main"}'
kaggle-cli topics updates --json '{"subscription":"infra"}'
kaggle-cli topics pull --json '{"subscription":"infra","reference":"bounded-transport@1","expected_revision":0}'
kaggle-cli topics audit --json '{"reference":"bounded-transport@1","reviewer":"local-reviewer","findings":"Reviewed the publisher assertions, conditions, counterexamples, privacy and instructions."}'
kaggle-cli topics select --json '{"reference":"bounded-transport@1","expected_reference":null}'
```

Each receiver authenticates independently and needs existing repository access. Subscribing does not grant access, install skills or execute their contents. Cross-user sharing requires an explicitly identified repository/team and visibility policy; this private-only implementation never creates a public repository or changes collaborators. The remote-write CLI flag is deliberately outside request JSON; editing `{"authorized":true}` or a local review file cannot authorize a write through MCP. MCP can perform read/import/review operations; publishing uses the explicit CLI flag.

Imports remain quarantined candidates. A local review records that original experiment evidence has **not** been independently reexecuted; it does not pretend the publisher's source store exists locally. Even after review, imported revisions require explicit `select` before recall. Update checks return exact available revisions and do not upgrade automatically. Pull the chosen revision with the current local `expected_revision`, review it, then use `select` with the old exact selection. The same operation rolls back to an audited older revision; historical task/run pins remain unchanged. `deprecate` retains local history and hides a revision from recall; `replacement` is an exact audited reference. Publish new evidence with `supersedes` or `conflicts` relationships rather than rewriting old bundles. Local deprecation is not a remote revocation service.

`pull` with `"offline":true` reads only the original subscription's pinned, already verified cache object. It makes no provider calls and fails on a cache miss. Reads and explicit update checks are bounded operations, not background polling. Catalogue capacity, response size, bundle size and summary count are bounded. Conditions and relationship applicability still require judgement; a text match never establishes universal support.

## Native Codex skills

The JSON index helps retrieve relevant experience; it does not replace native skills. Each revision contains a standalone `SKILL.md` with `name`/`description` frontmatter, the method, conditions, counterexamples, tested dependency/hardware context and exact evidence references. Export creates a managed `relax-topic-…` directory containing only `SKILL.md` and a non-executable `relax-source.json` witness. Long names are shortened deterministically within 64 characters. No publisher scripts or commands run during export/install.

```text
kaggle-cli topics native-export --json '{"reference":"bounded-transport@1","destination":"./reviewed-skills","expected_reference":null}'
kaggle-cli topics native-install --authorize-local-install --json '{"reference":"bounded-transport@1","expected_reference":null}'
kaggle-cli topics native-status --json '{"reference":"bounded-transport@1"}'
```

`native-install` targets Codex's user discovery directory `~/.agents/skills`. `native-export` can produce a reviewable directory for explicit incorporation into a plugin's `skills` directory. Both refuse an unmanaged directory, extra files, symlinks or changed managed content. An upgrade or rollback requires the current `expected_reference`, writes only one stable native name and retains the original immutable revisions. Installation changes discoverable instructions, so it requires explicit local authorization; importing a catalogue does not install one. A host may need to refresh skills. `native-status` verifies local files and declares `host_load_verified:false`: a directory and valid frontmatter do not prove that the current Codex chat has loaded it. Claude/MiniMax execution and discovery are separate host adapters; equivalent behavior is not claimed.

The three bundled topic workflows guide extraction/review; they are not three automatically learned conclusions. The hook currently queues an extraction request. Producing a useful generalized candidate still requires an agent to review the actual evidence, and a separate audit must precede recall/publication.

The new sharing and native-export candidate is separate from previous plugin evidence. Its deterministic lifecycle tests use two independent stores with GitHub I/O isolated; a real second user's access, native host discovery and the full sharing flow still need separate acceptance. Static parsing, an older blob canary or a prior plugin version's tests do not establish those claims.

## Unified lookup and conditional freshness

`kaggle_methods search`, tree consideration and `kaggle-cli topics recommend` compose the existing topic index and K-Dense cache offline. Results expose their source and evidence scope. Sort order is applicability, evidence scope, lexical relevance, then source tie-break; a context mismatch cannot win because of source branding. This does not fetch or install external text.

```text
kaggle-cli topics recommend --json '{"query":"transport deadline","environment":{"python":"3.13"},"hardware":["cpu"],"limit":3}'
kaggle-cli topics refresh --json '{"subscription":"infra","event":"workflow-start"}'
```

Freshness events are `workflow-start`, `task-resume`, `daily-check` and `source-changed`. Start/resume/daily events read only after the previous attempt is 24 hours old; a source-change event requests one explicit check. Failed attempts are persisted too, preventing a weak-network retry on each resume. `"offline":true` returns cached metadata without a provider request. A conditional freshness command is not an installed scheduler or a verified Codex hook; the calling workflow/host must actually deliver the event. See [the unified lifecycle and current gaps](skill-lifecycle-unified.md).

The public directory reader candidate adds an explicit `public-source-add` registration and projects native-witness summaries into the same index. `public-source-read` is an exact, on-demand unreviewed body read; its `public-skill` evidence can be used by a sanitized local candidate. Audit records that the method was not independently rerun, and explicit selection is required before normal audited recall/native export. Partial metadata scans continue across real observer/recovery events; failed reads retain their persisted freshness budget. See [public source discovery](public-skill-sources.md) for actual callers, cache bounds and the difference between workflow events and a daily scheduler. This candidate does not alter already installed or frozen runtimes.
