---
name: team-collaboration
description: Coordinate people developing one task in a shared GitHub repository, with explicit task leaders, k-of-n approval, separate workspaces and versioned synchronization. Use for shared task setup, responsibility claims, team progress and merge readiness; not for ordinary single-user Git commits.
---

# Shared task collaboration

At each new task's start, ask who its leaders are and how many distinct leader
approvals are required. Offer known repository participants as choices when
available; do not silently appoint the agent or require unanimity. Respect an
explicit selection already supplied by the user. Persist the selected members,
leaders and quorum with the task. Resuming that task reuses this policy.

Use the plugin CLI, `kaggle-cli team <action> --json @setup.json`. It also accepts
`--repo owner/repository --task-id task-id`. Missing setup fields are returned as
`needs_setup`. Read the existing task before changing it; supply its expected
revision rather than overwriting a stale snapshot.

Share the task requirements revision, responsibilities, relative paths,
dependencies, branches, exact source commits and hashed artifact references.
Each participant maps the shared repository to their own workspace with `join`.
Credentials, private chat text and absolute local paths stay on that machine.

Keep separate working branches for independently reviewed changes. A leader is
a task responsibility, not a grant of GitHub permissions. Approval must bind the
candidate head, integration base, requirement revision and policy revision.
Repeated votes do not increase the quorum; revoked or stale votes do not count.
Require the named checks on the actual integration candidate. A clean text merge
does not establish compatible behavior.

Local votes and CI assertions are labeled unverified; do not present them as
GitHub approvals. Use the adapter's authenticated identity and native review
records for remote authority. Read the protected policy at its fixed commit,
not an unchecked policy supplied by the candidate branch.

`refresh` reads shared state. `sync` requires the user's explicit repository
write authorization and the CLI `--authorize-remote-write` switch. An offline
outbox is pending, not delivered. A SHA/revision conflict requires reading and
reconciling both changes; never use last-write-wins or a force push.

For bounded background synchronization, use `watch-prepare` with the selected
actor, branch and observation window. It only saves local configuration.
`watch-start` requires the returned `state.config_sha256` as
`expected_config_sha256`; `watch-status` and `watch-stop` inspect or stop it.
The default watch only reads. Enabling outbox publication requires the explicit
CLI `--authorize-remote-write` switch at preparation, under existing repository
write authorization. An ambiguous write is reconciled by reads, never replayed.
This watch does not wake a chat or execute the next development step.

Use `relax-agent team resume --json @task.json` for continuity; `task.json` only
needs its saved `competition` key. It derives current base/kept/refuted state
from the authoritative tree and preserves legacy notes without rewriting that
tree. `team handoff-write` merges goal, constraints, environment, quota-as-of,
blockers and next-step metadata. `team handoff-status` discovers checkpoints.
These are team commands, not a separate handoff skill or MCP capability.
Apply `presence-mode` only where a real choice remains open; existing user
authorization still controls the task. An unreviewed research plan must stay a
draft, rather than becoming an unattended approved plan through a checkpoint.
Do not ask again for an already selected task policy or archive mapping.

`team handoff-sync` uses the configured private GitHub archive. Its first
authorized call previews the exact export hash; after reviewing the exported
summary, supply that hash as `reviewed_sha256`. The CLI also requires
`--authorize-remote-write`. Local workspaces and legacy raw documents are kept
out of this shared summary; artifact references retain their source versions.
No content hash preview or pending upload means the peer has received it.
For example, after reviewing the exact preview, use
`relax-agent team handoff-sync --authorize-remote-write --json @reviewed-export.json`.

For cross-device workers, `events-emit` writes structured notifications to a
durable local outbox; `events-read` resumes the inbox cursor. Worker IDs and
GitHub people are distinct. Multiple worker IDs never add votes for one person.
Remote delivery and Codex wakeup require an actually deployed and verified
receiver; local inbox/outbox or an HMAC validation function does not prove this
route is operational. See [protocol boundaries](../../docs/distributed-agent-protocol.md).

`merge-check` evaluates readiness; it does not merge. `record-merge` records an
externally completed merge. Do not publish a PR, approve for another person,
message teammates or merge merely because the leader policy has been selected.
Follow the user's current publication and final-review authorization.

See [the collaboration reference](../../docs/team-collaboration.md) for the
implemented schema, GitHub adapter and current security boundaries.
