# collab — 协作与交接

**What this category answers:** how does this work outlive the current session, and when is a
GUI actually the right response?

| Skill | Use it when |
|---|---|
| [`github-auth`](../github-auth/SKILL.md) | A handoff should reach another machine and this machine cannot authenticate. Browser device flow, PAT fallback, and saying "local only" honestly. |
| [`team-collaboration`](../team-collaboration/SKILL.md) | Different people share a task, explicit leaders and an approval quorum while keeping credentials and workspaces separate. |

## Team continuity checkpoints

Its whole value is that an agent which has never seen this plugin can read the file and
continue correctly. That is why the document is **derived from `tree.json`** rather than from
recollection: a handoff that claims a base the tree does not have is worse than no handoff,
because the next agent will build on a fiction.

Order matters, because it is the order a cold reader needs: the rules and link, where we are
and what the base now costs, how it was produced (including an accelerator that was requested
but never granted), what is already refuted, the next experiment, the gotchas, and the paths.

Write one at a checkpoint, not after every run. If nothing about the base, the refuted set or
the next step changed, the old document is still true.

## Remote sync is a bonus, not a prerequisite

The local file already covers a same-machine relay between agents, because the filesystem is
shared. A remote repo covers a cross-machine one, and the transport is chosen at runtime:
`git` if present, the REST API if a token exists, local only otherwise. That last case is not
a failure — report the handoff as **local, not lost**.

Two principles that generalise beyond this plugin: a published plugin must never ship the
author's own OAuth `client_id` (that would make every user authorise against someone else's
registration), and a token only ever lives in an environment variable or a separate
credentials store, never in a config file that gets committed.

## When a widget is the wrong answer

The most common failure is turning a status report into a form. If the user asked *what is the
state*, the state is the answer and it is plain text. A widget is warranted when a real choice
is pending — signing in, switching account, picking an engine, choosing where the handoff goes.
The tell: if every option in the widget leads to the same next action, it is not a decision.

## Cross-references

- `research` and `experiment` both feed this category.
- `identity` owns the account picker; the relevant business skill decides whether to offer one.

## Bound edges (rendered from `../relationships.json`)
These rows are **rendered from `skills/relationships.json`**, the single source of truth for
how the skills in this package relate, and for the live state those relationships are gated
on. `tools/check_plugin.py` fails the build if this table drifts from that file, so the graph
cannot rot back into loose prose. To change a relationship, edit `relationships.json` and
re-run the checker.

Edge types: `needs` = prerequisite, `dispatches` = launched at runtime, `produces` = this
skill's output is the other's input, `browses` = must actually open this source, `asks` =
consulted for a decision, `enforces` = the gate is attached to that tool, `widget` = rendered
by that visualizer, `gate` = decides whether a widget is warranted, `loops` = feeds back.

| Edge | Why it holds | Marker |
|---|---|---|
| `search-engine` -> needs `presence-mode` | its 'ask' action reads the presence state, so the ask-or-auto decision is made by the tool rather than remembered by the agent | <!-- edge:search-engine->presence-mode:needs --> |
| `rsi-experiment-tree` -> produces `team-collaboration` | the base, its cost and the refuted set are read from the tree, never from recollection | <!-- edge:rsi-experiment-tree->team-collaboration:produces --> |
| `team-collaboration` -> needs `rsi-experiment-tree` | the document is derived from the tree so it cannot claim a base the tree lacks | <!-- edge:team-collaboration->rsi-experiment-tree:needs --> |
| `team-collaboration` -> dispatches `github-auth` | the relay should reach another machine, and only then | <!-- edge:team-collaboration->github-auth:dispatches --> |
| `github-auth` -> needs `team-collaboration` | it authenticates the transport for a handoff, and owns no handoff content | <!-- edge:github-auth->team-collaboration:needs --> |
| `presence-mode` -> asks `cloud-account-management` | picking which account is a cheap reversible call when the user is away, and a question when they are present | <!-- edge:presence-mode->cloud-account-management:asks --> |
| `presence-mode` -> asks `experiment-launch` | engine and time limit are auto-decided when away only within a stated, conservative cap; never past remaining quota | <!-- edge:presence-mode->experiment-launch:asks --> |
| `presence-mode` -> asks `approach-decision` | fork-vs-write defaults to the auditable path when away | <!-- edge:presence-mode->approach-decision:asks --> |
| `presence-mode` -> asks `log-monitor` | a terminal state auto-advances to the next tree node when away, and reports when present | <!-- edge:presence-mode->log-monitor:asks --> |
| `presence-mode` -> asks `team-collaboration` | a handoff may be drafted unattended, but pushing it anywhere is never auto-decided | <!-- edge:presence-mode->team-collaboration:asks --> |
| `presence-mode` -> asks `kaggle-competition-research` | the two research agenda questions and the plan review are asked in either mode, so research stops and waits for them; between them research self-advances, and research decides what the questions ask | <!-- edge:presence-mode->kaggle-competition-research:asks --> |
| `presence-mode` -> asks `search-engine` | present: ask which engine for a discovery search. away: use the default and record it. Direct navigation to a known URL is exempt either way. | <!-- edge:presence-mode->search-engine:asks --> |
| `rsi-experiment-tree` -> needs `evidence-sources` | the tree refuses a concluded node with no provenance, and this is how provenance is supplied - neither half works alone | <!-- edge:rsi-experiment-tree->evidence-sources:needs --> |
| `evidence-sources` -> needs `rsi-experiment-tree` | a source is stored so a node can cite it; a store nobody cites is a reading list, not evidence | <!-- edge:evidence-sources->rsi-experiment-tree:needs --> |
| `kaggle-competition-research` -> produces `evidence-sources` | every paper and repo the sweep opened is stored once - from method's fetches and from field and forensics - so a later review can re-read it instead of re-searching, and a source nobody stored reads as a source that does not exist | <!-- edge:kaggle-competition-research->evidence-sources:produces --> |
| `sources-store` => enforces `experiment-tree` | a node citing a source id that is not in the store is refused, so provenance can never dangle | <!-- edge:sources-store->experiment-tree:enforces --> |
| `technical-report` -> produces `rsi-experiment-tree` | the report is written from action='report' on that tree; every sentence traces to a row | <!-- edge:technical-report->rsi-experiment-tree:produces --> |
| `technical-report` -> needs `scientific-plotting` | the figures come from analyze, and the ones it could not draw are stated as a limitation | <!-- edge:technical-report->scientific-plotting:needs --> |
| `technical-report` -> needs `evidence-sources` | the bibliography is the tree's own sources, each with the sentence that supports the claim | <!-- edge:technical-report->evidence-sources:needs --> |
| `technical-report` -> needs `team-collaboration` | the handoff and the report are two documents off one tree - continuity versus publication | <!-- edge:technical-report->team-collaboration:needs --> |
| `technical-report` -> dispatches `github-auth` | the code repository link in the report, when this machine cannot authenticate | <!-- edge:technical-report->github-auth:dispatches --> |
| `technical-report` => enforces `dataset-publisher` | artifacts too large for a git host go to a Kaggle dataset, and the report carries the URL | <!-- edge:technical-report->dataset-publisher:enforces --> |
| `ruler-audit` -> needs `evidence-sources` | the two variance layers and the five stall buckets are adapted from published work, and an adaptation whose source cannot be re-read is indistinguishable from a guess | <!-- edge:ruler-audit->evidence-sources:needs --> |
| `kdense-methods` -> produces `evidence-sources` | a skill that was actually downloaded and read is stored with its name and the upstream commit, on the same relations as a paper, so a later review can re-read it instead of re-searching | <!-- edge:kdense-methods->evidence-sources:produces --> |
| `kdense-methods` -> needs `github-auth` | the scrape and the download are authenticated, and a refused request is not evidence that anything is missing - the two have to stay distinguishable or the index is retired for a reason nobody can see | <!-- edge:kdense-methods->github-auth:needs --> |
| `presence-mode` -> asks `kdense-methods` | a download that fails stops and asks, because a method that is silently missing reads as a method that does not exist; away, the decision to continue on cache is recorded and marked for the user's return | <!-- edge:presence-mode->kdense-methods:asks --> |
| `team-collaboration` -> needs `github-auth` | explicit remote sync is requested and this participant has no existing verified repository authentication | <!-- edge:team-collaboration->github-auth:needs --> |
| `team-collaboration` => enforces `team-tasks-driver` | task mutation checks revisions, dependencies and distinct current-candidate votes; local assertions never replace GitHub authorization | <!-- edge:team-collaboration->team-tasks-driver:enforces --> |
| `infra-experience` -> needs `evidence-sources` | topic experience must retain exact source or independently reviewed run evidence and its applicability conditions | <!-- edge:infra-experience->evidence-sources:needs --> |
| `operator-experience` -> needs `evidence-sources` | topic experience must retain exact source or independently reviewed run evidence and its applicability conditions | <!-- edge:operator-experience->evidence-sources:needs --> |
| `hardware-experience` -> needs `evidence-sources` | topic experience must retain exact source or independently reviewed run evidence and its applicability conditions | <!-- edge:hardware-experience->evidence-sources:needs --> |
