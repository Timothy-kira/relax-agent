# One skill lifecycle, multiple sources

This document separates executable candidate behavior from planned adapters. The current Codex chat still uses the previously installed runtime; new source code, valid metadata and a CLI do not prove that a new native MCP tool or skill is loaded in that chat.

## Current candidate

All accumulated experience uses the existing `topic-skills/index.json`, immutable `id@revision` folders and the original task/run/source evidence. The GitHub catalogue is a projection of that index. It is not a second experiment tree or a competing local catalogue.

| Capability | Implemented scope | Acceptance boundary |
| --- | --- | --- |
| Task → reusable experience | Terminal review hook queues extraction; an agent writes a sanitized candidate; audit binds exact evidence | The hook does not automatically invent or validate a general method |
| Management and recall | Immutable revisions, deduplication, environment/hardware/conditions, evidence, relations, bounded summary lookup | Metadata matches need applicability judgement |
| Private sharing | Explicit CLI write to configured private GitHub archive; compare-and-swap catalogue; exact pinned subscription/import | Requires preexisting access; no collaborator, permission or visibility changes |
| Receiver review | Imported candidate is quarantined; local review distinguishes publisher assertions from reexecuted evidence; explicit selection | Two-store regressions with isolated provider I/O are written in the candidate; actual cloud execution awaits its result and does not establish real two-user access |
| Upgrade/rollback | Explicit exact revision selection and managed native installation; historical experiment pins remain fixed | No automatic selection, installation or execution |
| Native Codex format | Standalone frontmatter + `SKILL.md`, source witness and stable managed directory | Files can be verified; actual host discovery is a separate check |
| Unified method lookup | Existing `kaggle_methods search` and tree consideration compose topic and cached K-Dense lookup | No third-party body fetch during experiment declarations |
| Freshness | Explicit typed workflow event, per-subscription 24-hour gate, durable failed-attempt state and cached results | This is not a scheduled job or an undocumented Codex event API |
| Public directory discovery | Candidate reads bounded native-witness summaries into the same index, fixed commit/hash, partial cursor and on-demand body cache | Its own cloud regression/independent acceptance is pending; installed 1.39.1 is unchanged |

The first sharing/native batch and the subsequent discovery/freshness increment have separate frozen evidence. Consult their actual cloud result before claiming either passed. The private archive's older small blob canary is only transport evidence.

## Retrieval policy

Sort declared applicability first, then evidence scope, lexical relevance and finally source preference. Locally reviewed evidence ranks ahead of unvalidated external method descriptions in the same applicability class. A declared mismatch ranks below an unconfirmed alternative regardless of source. Every recommendation exposes `source`, `applicability`, `evidence_scope` and `ranking_order` so the reason is reviewable. Missing hardware or dependency information remains unconfirmed.

K-Dense keeps its existing cached adapter and external allowlist/pinned-fetch/injection-scan gates. It is an optional methodological fallback. The plugin does not delete its attribution or promote downloaded instructions into authority. Normal lookup is offline; explicit adapter refresh and download remain separate operations.

## Source identity and ownership

The durable external identity is `(repository or provider, native name, revision, SHA256)`, not a display name alone. Current local `id@revision` imports reject a collision with different content or origin, even when another source reuses a name. The existing index's subscriptions retain repository/branch and immutable archive witnesses. Future source adapters must add provenance/capability projections inside this same index; they must not build another skill registry.

Existing market-installed and user-authored local skills stay in their original supported locations. They are not migrated, reuploaded or overwritten merely because they can be discovered. Market update checking must use that market's documented provider capability. A source without a supported API remains manual/local-only; the plugin cannot promise automatic updates for every marketplace. There is currently no generic marketplace adapter or universal source-registry synchronization engine.

Native installs use `skills/<managed-name>/SKILL.md` plus a non-executable source witness when exported into a plugin/repository, or Codex's supported user skill directory. A single managed name represents the selected revision. Nonmanaged directories, symlinks, extra files and dirty content are rejected rather than force-replaced. The immutable source versions support rollback. A future dirty-vs-upstream editor must show base/local/upstream differences and save a separate local revision; automatic three-way content merging is not implemented.

## Private team library and public Relax Agent library

`Timothy-kira/relax-agent` is an independent public skill area, **not the official redai-studio/Relax implementation**. Its initial published scope is the reviewed repository skeleton. It does not replace the configured private artifact archive. Current `topics share` explicitly rejects public repositories; its private invariant must never be silently removed to make the new library work.

Public publication uses a separate candidate adapter and explicit publishing proposal: exact allowlisted target repository and branch, native name, fixed source revision/hashes, reviewed sanitized `SKILL.md` and a minimal public audit summary, authenticated actor, required access, and a diff for review. A separate CLI authorization flag permits only this exact frozen proposal. Three regular skill files are submitted together through one tree/commit and a non-force branch update; old unrelated repository contents remain in the base tree. Exact readback verifies success. Unknown mutation replies are not replayed; unknown tree/commit creation may require manual reconciliation, while an unknown branch update can be resolved if the exact new head and files are observed. Source/run coordinates and original private audit text are excluded from the public renderer. Author metadata uses the authenticated actor's GitHub noreply identity.

Preparing a proposal or PR does not authorize a merge. Publishing must not include raw task logs, chats, credentials, private paths, account profiles or the old Task 13 archive. Common-pattern privacy checks are only a floor; review the entire diff. The public directory reader is a separate follow-up candidate with actual observer/recovery callers and remains pending its own acceptance; see [its scope and limits](public-skill-sources.md). A universal market adapter and team proposal/merge workflow are not yet implemented. `native-export` prepares a reviewable artifact; it does not publish it. See [the public proposal commands and failure boundaries](topic-skill-publication.md) and the actual frozen release results for publication acceptance.

## Events and offline recovery

Local candidate/audit writes update the existing topic index immediately. The actual review-completed workflow already writes one immutable extraction request. Subscription freshness accepts only `workflow-start`, `task-resume`, `daily-check` or `source-changed`; normal start/resume events perform no network request within 24 hours of the last attempt. Persisting a failed attempt prevents weak-network resume loops. Offline events return cached state without provider or model calls. An uncertain publication performs readback reconciliation, not another write.

An explicit daily-check event reads at most that selected catalogue and never selects or installs an update. It becomes a daily execution only when attached to an authenticated, documented host scheduler/workflow. The existing packaged SessionStart hook is a Claude context hook; it is not evidence of a Codex SessionStart event or a Codex daily scheduler. No second watcher is started, no model polls GitHub and no claim is made that a powered-off computer executes these events.

## Remaining work before broader claims

1. Pass the frozen private CPU lifecycle and discovery/freshness regressions, retaining failed attempts.
2. Verify one actual native Codex discovery/install/rollback in an authorized isolated host directory; frontmatter validation alone is insufficient.
3. Run an authorized real second-user access/import canary; isolated two-store tests do not establish multi-account permissions.
4. Validate the public-publish candidate separately, then conduct a specifically authorized small live publication/readback; it is distinct from private archive transport.
5. Add only concrete marketplace/host adapters with documented APIs, bounded change notifications and evidence; do not infer universal capabilities.
