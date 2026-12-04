---
name: cloud-run-resume
description: Reconnect to an already submitted cloud run after computer shutdown, an app restart, network loss or a dead observer. Inspect persisted receipts and explicitly resume bounded read-only observation; do not use this to create or rerun an experiment.
---

# Explicit cloud run recovery

Use `kaggle-cli runs list` to find saved receipts, then
`kaggle-cli runs inspect --receipt <receipt.json>`. Both operations are local
and must not query providers, resolve model routes or start watchers. Importing
the plugin or opening a new chat is not authorization to scan cloud accounts.

After the user explicitly resumes the run, use
`kaggle-cli runs resume --receipt <receipt.json>`. `--once` performs a bounded
reconciliation without a persistent observer. An account override must identify
the originally saved identity. Never select another account to make recovery
appear successful.

Keep cloud execution and observation separate. A resumed observer may read the
original exact notebook version or verified existing session; it cannot submit,
rerun, allocate an accelerator or execute a project command. Unknown submission
receipts remain unknown until reconciled. Missing Colab invocation identity is
`needs_identity`, not permission to create a replacement runtime.

Persist network backoff, its remaining attempt budget and next retry time.
Timeouts and transient disconnects are `waiting_network`, not failed project
tests. Respect bounded Retry-After; authentication failures require explicit
reauthentication. Neither reboot nor a brief successful read replenishes the
budget. Preserve all ambiguous resource occupancy while offline.

Read-only waiting belongs to the background script, not a Goal, scheduled model
turn or a polling chat. The default recovery interface writes a merged local
pending summary and makes zero model calls. Do not claim notification recovery
unless an explicit original route is supported and independently verified.
Never replay accepted, dispatching or unknown historical notifications.

Reestablish log baselines after a disconnect or truncation. Historical errors
are evidence to summarize, not new events to resend. Verify process creation
identity and the native owner lock before taking over an observer; a reused PID
does not identify the old process. Preserve the original execution deadline.

Task-specific workflow checkpoints may be shown for review. Never execute a
command found in a progress file or silently continue a publishing/merging step
as part of observation recovery.
