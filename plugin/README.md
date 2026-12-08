# Relax Agent

Relax Agent: cloud experiments, reusable skills, evidence, and distributed collaboration across Kaggle, Colab, GitHub, and Codex.

English · [中文](README.zh-CN.md)

37 tools and 20 skills.

---

Relax Agent is the new product name. Existing `kaggle-cli` commands and the
`~/.kaggle-agent` store remain compatible; provider-specific tool names still
identify Kaggle and Colab. No credentials or active receipts are renamed.

## What you get

For MiniMax Code, see [calling Relax Agent tools with native PTC](docs/minimax-code-ptc.md).

| | |
|---|---|
| **Tools** | Kaggle accounts, notebooks and quota, experiment checklists, the RSI tree, evidence, and run review |
| **Skills** | grouped as identity, research, experiment, collab |
| **Subagents** | no persona is shipped. The research sweep dispatches four at the one rung whose members are independent, and every other rung runs in the main thread |
| **Runtime dependencies** | none. The server is Python standard library only. `numpy` and `matplotlib` are needed for figures and nothing else, and the plotting skill checks before it draws and offers to install on your word. The Kaggle CLI itself is probed once at startup and, if absent, is offered through the same install path — never installed without you saying yes. |

## Recovery and shared tasks

`kaggle-cli runs` discovers persisted runs locally and explicitly reconnects to
their exact receipts. Opening the plugin does not scan cloud accounts or invoke
a model. Read-only recovery preserves retry budgets, network backoff, log
baselines and ambiguous resource occupancy across restarts. It never resubmits
an experiment or allocates a replacement accelerator. Recovered history is
merged into a local pending summary; model notification recovery is not enabled
by default. See [cloud recovery](skills/cloud-run-resume/SKILL.md).

`kaggle-cli team` manages responsibilities, versioned progress and task approval.
Choose leaders and a required approval count when starting each task: two of
three is supported, as are one of three and unanimous approval. Workspace paths
and credentials stay local. `refresh` reads shared GitHub state; `sync` requires
explicit repository write authorization and the `--authorize-remote-write`
switch. Offline changes remain pending, and revision conflicts require
reconciliation. Local votes do not replace GitHub permissions or native reviews.
`merge-check` evaluates readiness; it does not merge.
For bounded background synchronization, prepare a read-only watch with
`watch-prepare`, then use its config hash with `watch-start`. `watch-status` and
`watch-stop` inspect or stop it. Publishing pending changes needs explicit write
authorization at preparation. The sync watch does not invoke a model.

From a source checkout, use the same CLI without an installed alias:

```text
python -B mcp/relax_agent.py runs list
python -B mcp/relax_agent.py runs inspect --receipt /absolute/path/receipt.json
python -B mcp/relax_agent.py runs resume --receipt /absolute/path/receipt.json
python -B mcp/relax_agent.py team init --json @task-setup.json
python -B mcp/relax_agent.py team refresh --json @task-location.json
```

See [team collaboration](docs/team-collaboration.md) for the schema, approval
binding, fixed repository/task discovery path and current security boundaries.

---

## Architecture

### How a call reaches the tools

The plugin keeps its 64 modules under `mcp/`, with provider execution and local coordination sharing the same entry points.

![How a call reaches the tools](docs/architecture-launch-path.svg)

Codex starts the stdio server from [its MCP configuration](.mcp.json). The MiniMax manifest uses its own bootstrap to locate the same server.

| | |
|---|---|
| `mcp/agent_server.py` | the self-locating entry. A local install is `<root>/kaggle-agent`; a Marketplace install is cached under a content hash, further down. Neither is matched on a directory name, because a hash directory is not a name. |
| `mcp/kaggle_server.py` | MCP protocol and dispatch. Every Kaggle tool resolves credentials, then asks for the CLI command — a value cached per process, so it is probed once rather than once per call. |
| `mcp/credentials.py` | multi-account store. `token_for()` reads without writing, which is what makes a per-call `account=` safe. |
| `mcp/experiment_tree.py` | the RSI tree. |
| `mcp/atomic_file.py` | atomically replaces metadata files and retries temporary Windows sharing errors. |
| `mcp/deps.py` | what this machine can do, and the one route that may install something. |

`mcp/call_tool.py` | drives that same server as an ordinary subprocess, for a subagent that is not
given its tools. Other modules cover evidence, handoff, GitHub sync, log monitoring,
plots, presence, search selection and structured input.

### The four categories

![Seventeen skills, four layers](docs/architecture-skill-layers.svg)

A category is a grouping you read; an edge is a dependency the checker enforces. The full graph
lives in [`skills/relationships.json`](skills/relationships.json) and is rendered into
[`skills/README.md`](skills/README.md).

| Category | The question it answers | Skills |
|---|---|---|
| **research** | What is this competition, and what do I build? | `kaggle-competition-research`, `approach-decision` |
| **experiment** | How do I run it, watch it, and learn from it? | `experiment-launch`, `log-monitor`, `rsi-experiment-tree`, `scientific-plotting`, `ablation-design` |
| **collab** | How does the work outlive this session, and when should I ask? | `team-collaboration`, `github-auth`, `presence-mode`, `evidence-sources`, `technical-report` |

### Try asking

- *"Research the ARC Prize 2026 competition."*
- *"How much GPU quota do I have left?"*
- *"Should I write this myself or fork the top public notebook?"*
- *"Track my ablation experiments in a tree."*
- *"Watch this run's log and tell me when it errors."*
- *"Write a handoff so another agent can pick this up."*

---

## Install

Download [Relax Agent 1.39.13](https://github.com/Timothy-kira/relax-agent/releases/tag/v1.39.13)
and extract the `relax-agent` directory.

- Codex: run `codex plugin marketplace add ./relax-agent`, then
  `codex plugin add relax-agent@relax-agent-companion`.
- MiniMax Code: copy the directory to `~/.minimax/plugins/relax-agent`.
- Antigravity: copy the directory to `~/.gemini/config/plugins/relax-agent`.
- Claude Code: run `claude plugin marketplace add ./relax-agent`, then
  `claude plugin install relax-agent@relax-agent-companion`.

Upgrade the existing installation in place. After the new plugin is enabled, use the host's
plugin manager to retire any older Relax Agent or Kaggle Agent registration. In Codex, keep
`relax-agent@relax-agent-companion` when MiniMax Design has already set it up.

Open a new host session after installation. Existing account state stays in the user data directory.

### Before the first call

| Requirement | Why |
|---|---|
| Python reachable **as `python`** | `servers.mcp.json` launches the server as `python`, so that exact name has to resolve. `python --version` is the check. |
| The Kaggle CLI | The tools shell out to it. If it is missing, `kaggle_sources action="doctor"` says so and offers to install it once you agree. |

**On macOS and Linux**, a machine that ships `python3` only has no `python`, and the symptom is a
plugin that installs cleanly and then exposes **no tools at all**. An empty tool list means the
interpreter was not found, not that the plugin failed to register. One line fixes it:

```bash
mkdir -p ~/.local/bin && ln -sf "$(command -v python3)" ~/.local/bin/python
```

Edit the installed manifest instead and the next update overwrites it. If the server still does not
come up, `python3 -B mcp/agent_server.py` starts it by hand and shows the error.

**A local copy that vanished from the plugin panel.** MiniMax Code 3.1.0 refuses a local plugin
directory that contains any hardlink, `.git` included, and logs nothing when it does. `git clone`
from a local path hardlinks `.git/objects` by default, so clone a working copy into
`~/.minimax/plugins` with `--no-hardlinks`, or from the GitHub URL.
`python tools/check_plugin.py` reports any hardlink it finds.

Both entry points under `bin/` are Python files with a shebang and no executable bit, invoked
through the interpreter — `python3 bin/kaggle-cli.sh`, `python3 bin/run-mcp.sh` — so one command
works on every platform and a packaged file mode never has to survive a checkout.

### Credentials

No token, key or account name is committed here, and the repository is scanned for them on every
validation run. Credentials resolve from your environment or from `~/.kaggle-agent/accounts.json`,
and a token you paste into the conversation is saved to your own store — never written into a
skill, a manifest, a log, a chart, or a handoff. A store at the previous location
(`~/.kaggle-cli/accounts.json`) is copied across on first read and left in place.

---

## Experiment workflows

| Workflow | How it works |
|---|---|
| Parallel launches | Use `kaggle_kernel_launch` for one run and `kaggle_kernel_batch` for independent shards. Use `experiment_resource_pool` to see account and hardware claims across chats. Split CPU, GPU, and NPU work by hardware, and use a previous baseline only when its recorded source, environment, workload, and metrics match. |
| Live logs and run hooks | `kaggle_kernels_logs` supports bounded follow. A monitored launch binds the account, notebook and exact version. The watcher records progress and terminal events locally. To notify the current Codex chat, configure the event adapter and verify delivery for that chat with explicit authorization. |
| Review and verification | Use `kaggle_run_review` to claim and review one terminal event at a time, record its verdict in the RSI evidence, and bind a declared verification run when repairs are needed. A failed run remains in the ledger. |
| Parallel experiment branches | Register siblings with `kaggle_parallel_batch`. A sole reviewed keep is selected automatically. When multiple candidates are kept, record the choice explicitly. If none is kept, return to the parent and explore another path. |
| Task checklists | Use `kaggle_task_checklist` to save requirements and stage-specific constraints with versioned sources. Keep required obligations distinct from guidance; planning and review share a frozen declaration pin. See [task contracts](docs/task-checklists.md). |
| Colab CLI | The plugin delegates remote execution to the [official Google Colab CLI](https://developers.googleblog.com/introducing-the-google-colab-cli/). The wrapper manages saved profiles, session ownership, logs, stop requests, and the same RSI review workflow. Colab is exposed through the CLI. |

Install or upgrade the latest stable Google Colab CLI in the profile's existing environment.
For pip-managed installations, run that environment's `python -m pip install --upgrade google-colab-cli`.
The saved ADC and session configuration are reused across package upgrades.

Run these commands from the plugin directory to inspect the Colab interface.

```bash
python -B mcp/relax_agent.py colab --help
python -B mcp/relax_agent.py colab accounts list
python -B mcp/relax_agent.py colab doctor --account <profile>
python -B mcp/relax_agent.py colab plan --help
python -B mcp/relax_agent.py colab launch --help
python -B mcp/relax_agent.py colab review --help
```

See [experiment launch](skills/experiment-launch/SKILL.md), [log monitoring](skills/log-monitor/SKILL.md),
[account and CLI workflows](skills/kaggle-cli/SKILL.md), and the [RSI tree](skills/rsi-experiment-tree/SKILL.md).
Credentials, authorization receipts, logs and run artifacts are stored locally.

---

## RSI for Science

![RSI for Science: the experiment tree](docs/architecture-rsi-tree.svg)

`kaggle_experiment_tree` is the core of the package: a read-gated, validated DAG **and** a replay
simulator. *RSI* here is recursive self-improvement for science — the loop is the point, and it only
becomes a loop if the memory survives the session.

- **The gate is real.** `action="read"` returns a revision; `record` refuses a stale or missing one.
  Prose that says "check the current state first" gets skipped. A revision number does not.
- **A node must declare its failure layer** when it is reverted, so "this didn't work" becomes a
  claim about *where* it broke.
- **Replay scores your own history** under a candidate exploration policy, and `compare` always
  includes the policy you are running — so a recommendation can never be worse than the status quo.
  A replay is an estimate, not a measurement; it says what to try, not what will win.
- **Parent selection is non-greedy** (`score + progress + novelty`, with visit cooling) so a locally
  promising branch cannot starve the search.
- **Per-criterion effective cost.** A gain on one criterion that quietly costs you two others is
  visible as such, because the four cost flags are kept per criterion rather than flattened into
  one boolean.
- **Provenance is mandatory.** A node needs a linked source or an explicit `evidence:"local-only"`.
  A claim with no evidence behind it has to say so out loud.
- **`action="audit-report"` checks the finished prose against the ledger.** It refuses mechanically
  when a `mayNotClaim` sentence has been copied in, or when the tree claims an artifact that is not
  on disk. It **drives and never acquits**: a figure the tree holds proves evidence exists, never
  that it supports the sentence.

---

## Published method, before the experiment

Before committing to a direction, the agent looks for whether published experimental method
already answers it. `kaggle_methods` scrapes an index of scientific-agent skills from the page
upstream keeps for that list, ranks it against what you are about to do, and fetches what is
relevant. The index is not bundled here: a snapshot of someone else's repository is stale the
day after it is taken, and a stale answer to "is there published method for this?" reads as a
search that found nothing.

Four moments trigger it, and which one you are in decides whether it reaches the network:

| | When | Network |
|---|---|---|
| **Research** | at the `method` rung, between `survey` and `field` | yes — scrape, search, fetch |
| **Every declaration** | before each `declare` | no — local index only |
| **Stall** | after two or three flat rounds | no — local index only |
| **New branch** | when a branch opens on different data | yes — scrape, search, fetch |

The two that stay offline are the two that sit inside the experiment loop. `consider` returns the
same shortlist on every call, ranked by how rare the matching words are across the index, with the
words that matched attached so you can judge the hit rather than take it.

**The ruler goes first.** `ruler-audit` stage 2 asks whether the metric can resolve the change at
all; stage 4 asks what to do when it has stopped moving. Both run before any skill is consulted, in
both directions — a method cannot rescue a measurement that cannot see the result, and hunting for
a method before checking the ruler wastes the search.

**A new branch is where the previous answer stops applying.** Different data invalidates the old
refutations, so `consider` no longer carries a `revert` across a branch boundary or a changed
`controls.data`: the node stays in the match list, `consider` names the branch the refutation came
from, and the call is yours.

A download passes four gates in order — allowlist, pinned commit, cache first, scanner — and lands
outside the package. When one fails, the tool reports the HTTP status, the transport's own error
and an offline capability probe, and stops. Which of those is yours to fix, which is a stale pin,
and which is a rate limit are three different questions, and it declines to guess which one it hit.

---

## The tools

**Account and quota** — `kaggle_accounts` (add / switch / rename / list) · `kaggle_auth_status` ·
`kaggle_config_view` · `kaggle_quota` · `kaggle_accelerators`

**Kernels** — `kaggle_kernel_launch` (capped at 12h) · `kaggle_kernel_verify` · `kaggle_kernel_push` ·
`kaggle_kernels_list` · `kaggle_kernels_status` · `kaggle_kernels_logs` · `kaggle_kernels_output` ·
`kaggle_kernel_pull` · `kaggle_kernel_retire`

**Competitions** — `kaggle_competitions_list` · `kaggle_competitions_forums` ·
`kaggle_competitions_leaderboard`

**Science loop** — `kaggle_experiment_tree` · `kaggle_methods` · `kaggle_sources` ·
`kaggle_log_monitor`

**Collaboration and judgement** — `github_auth` · `kaggle_presence` · `kaggle_search_engine`.
Continuity is part of `relax-agent team resume` and `team handoff-*`; it is not a standalone MCP tool.

**What the code refuses, and what it leaves to the host.** Three calls act outside this machine
or change it, and each one does nothing unless the call says the user agreed:
`kaggle_kernel_retire` deletes only with `confirm` equal to `ref`, `kaggle_sources action="install"`
installs only with `confirm=true`, and `relax-agent team handoff-sync` writes only with `--authorize-remote-write` and the reviewed export hash. Without it
each reports what it would have done. `kaggle_local_launch` starts a local command once an
experiment node has been declared for it, and that declaration is something the agent can make
itself, so it is not a safety boundary: whether a local command may run is the host's tool
approval, and that is where it should be decided.

---

## Validation

```bash
python tools/check_plugin.py
python -B -m pytest -q tests
```

Around 1500 assertions covering the manifest, the skill graph and its rendered index, the tree
mechanics, the evidence chain, the plotting engine's backend, the secrets scan, and a live drive of
the MCP server over the wire. It is the reason the claims in the skills are claims rather than
intentions: a relationship described only in prose can rot, and one declared in the graph and
checked cannot.

Every file under a skill's `assets/`, `references/` or `scripts/` came from someone else, and all of
them are scanned for prompt-injection patterns on every run — with no allowlist, so a vendored file
added later is covered without anyone remembering. A clean scan is a floor rather than a verdict, and
the report says so rather than implying the content was cleared.

Seven probes drive the real thing rather than reading it: the transport, the ablation cycle, the
plot cycle, the claim audit, the monitor cycle, account scope, and the Marketplace layout — which
starts this package's own bootstrap against a Marketplace-shaped directory tree and asks the server
to answer `initialize`. Each probe is proved able to fail: five different breaks turn the layout
probe red, and the transport probe fails when a case gets no reply at all.

The checks include the failures this package actually had. `check_publishable` asserts that no
manifest path is excluded by `.gitignore`, that every gitignore directory rule is anchored, and
that no publishable file contains a credential — because a file once sat on disk, declared in the
manifest and linked from the graph, while the repository was short of it.

---

## Repository layout

```
.codex-plugin/plugin.json     Codex manifest
.mcp.json                     Codex stdio configuration
.agents/plugins/              repo marketplace
.minimax-plugin/plugin.json   MiniMax manifest
servers.mcp.json              stdio server, inlined bootstrap, cwd-independent
mcp/                          server, CLI, and provider modules
skills/                       20 skills for public workflows
  categories/                 the layering, as readable pages
  _shared/                    GenUI foundation, forked once
  relationships.json          the single source of truth for how skills connect
docs/                         the architecture figures, generated by tools/draw_architecture.py
tools/                        the enforcement layer
```

Redraw them with `python tools/draw_architecture.py`.

---

## Attribution

Eight bodies from the MIT-licensed
[K-Dense-AI/scientific-agent-skills](https://github.com/K-Dense-AI/scientific-agent-skills)
project (formerly `K-Dense-AI/claude-scientific-skills`) were taken at commit
`065b734670d7d990627dbc06a05b5a99be33f1f1`; seven are vendored whole, each under the host skill
that reads it and beside a copy of the upstream licence:

| Vendored body | Read by |
|---|---|
| `hypothesis-generation`, `scientific-critical-thinking` | `ruler-audit` — declaration and verdict review |
| `seaborn`, `scientific-visualization` | `scientific-plotting` — the figure stage |
| `scientific-writing`, `scientific-slides` | `technical-report` — the report and the talk |
| `scientific-brainstorming` | `kaggle-competition-research` — after the sweep |

`experimental-design` was taken and then dropped: it is a laboratory protocol, and the two ideas
in it that transfer — blocking, and what counts as a true independent replicate — are already
carried by `ablation-design` and `ruler-audit`. Shipping its scripts would have meant a `pyDOE3`
dependency for a matrix this package already enumerates.

`ablation-design` is separately adapted from the experimental-design and uncertainty-and-units
material. The method was taken; the dependency-heavy scripts were not. Original MIT licence and
upstream commit are recorded in the skill.

The bodies are shipped unedited, and that is deliberate: each host skill says in its own text what
it takes from them, what it declines, and why — including three places where this package's own
rules are stricter than upstream's. The vendoring is reproducible with
`python tools/fetch_kdense_bodies.py <commit>`.

The replay and non-greedy-selection design follows *Dream-RSI* (arXiv 2609.14858), adapted from a
linear child chain to a multi-child DAG; the per-criterion cost accounting follows *Effective
Feedback Compute* (arXiv 2605.29682). Both are cited in the skills and in `mcp/experiment_tree.py`,
with the places where the adaptation is not a literal port called out in the comments.

## Submission transport and recovery

Ownership checks and official CLI authentication may retry one transient read
within the original deadline. Only `IntrospectToken`, `GetKernel`,
`GetKernelSessionStatus` and `ListKernels` qualify. HTTP errors, certificate
errors and malformed responses do not trigger retries. `SaveKernel` is never
automatically replayed.

The push child writes a persistent boundary witness before entering Save. The
parent validates its nonce, process identity, input hashes and resource claim.
A complete, verified failure before Save is recorded as `not_sent`; missing or
partial evidence remains `unknown` and retains its resource slot.

A reviewed CPU continuation can consume one receipt-bound permit after fresh
identity, exact-version and latest-session checks. It keeps the original
unknown claim, counts both attempts toward the account limit, and preserves
the original receipt. Stable reads reduce risk but do not prove the earlier
request was never accepted. A dead launcher alone does not establish that its
CLI child ended; timed-out or killed writers need child termination evidence.

Proxy diagnostics can compare a configured route with a verified direct API
route. A deliberately selected route belongs to that invocation's environment;
the plugin does not change the system proxy or switch routes to replay a write.

## Licence

MIT.

Cross-task topic skills keep infrastructure, operator and hardware experience separate. Search bounded summaries with `kaggle-cli topics`, inspect exact audited revisions and their conditions, and retain evidence links. Review hooks create idempotent local extraction requests; they do not promote a single run into a general rule. See [topic skills](docs/topic-skills.md).

The public-source candidate also projects the independent Relax Agent community repository's `skills/` directory into that same index. Register it explicitly, then existing observer/recovery events refresh bounded witness metadata; bodies remain on-demand and unreviewed. Partial commit scans continue across later workflow events, and weak-network failures retain their backoff state. This is not a Codex SessionStart hook or a daily scheduler. See [public source discovery and current acceptance limits](docs/public-skill-sources.md).
