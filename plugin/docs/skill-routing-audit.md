# Skill routing audit — local candidate
Scope: actual public SKILL frontmatter, manifest, relation graph, category menu and the implemented entrypoint. This is a static routing audit, not proof that every real-world scenario executed. No usage telemetry exists; unknown usage is not treated as uselessness.
| Skill | Retained responsibility | Actual entrypoint | Boundary / repair |
|---|---|---|---|
| ablation-design | Separate causal changes and nuisance variation | RSI experiment declarations | Keeps the chosen metric/approach fixed while designing comparisons |
| approach-decision | Choose solution family or reuse versus build | Source ledger + RSI research/declaration | Distinct from measurement validity and experiment controls |
| cloud-run-resume | Reconnect to an existing run after shutdown/network loss | runs list/inspect/resume | Read-only recovery, not submit or rerun |
| evidence-sources | Version and connect external evidence supporting claims | kaggle_sources + source/node links | Source evidence, not a second experiment or topic index |
| experiment-launch | Submit a ready run under exact identity/resource budget | kaggle_kernel_launch; Colab CLI plan/launch | Reads saved task constraints; does not reopen established account/engine choices |
| github-auth | Resolve missing authentication for actual shared/remote work | github_auth + official gh login | Not a standalone handoff workflow; no credential duplication or automatic repo publication |
| hardware-experience | Retrieve audited hardware/ABI methods | topics search/read with hardware scope | Compatibility conditions required; no universal GPU claim |
| infra-experience | Retrieve audited infrastructure/environment methods | topics search/read with infra scope | Topic-specific retrieval, not task history; conditions/counterexamples required |
| cloud-account-management | Kaggle + Colab identity and account changes | Existing Kaggle store/tool; Colab CLI-only; unified accounts --provider | Renamed prior switcher; rename is plain CLI, separate visualizer removed |
| kaggle-cli | Kaggle provider operations | kaggle_* tools and provider CLI | Provider operations only; account policy belongs to cloud-account-management |
| kaggle-competition-research | Competition rules/data/field sweep before selecting an approach | Saved checklist + RSI preflight; competition sources | Do not trigger full sweep for ordinary framework patches or an already specified cloud verification |
| kdense-methods | Retrieve relevant published experimental method | kaggle_methods catalogue/download gates | Only when method retrieval can resolve the actual planning question |
| log-monitor | Observe existing runs and trigger evidence-based review | Persistent watcher/current-chat event adapter; Colab CLI review | Visualizer removed; Codex uses event route, not scheduled model polling |
| operator-experience | Retrieve audited operator changes | topics search/read with operator scope | Performance claims remain bound to input/hardware versions |
| presence-mode | Resolve an otherwise necessary user decision | kaggle_presence | Current user authorization persists; no repeated permission prompts from the skill |
| rsi-experiment-tree | Record experiment ancestry, outcomes and decisions | kaggle_experiment_tree | The experiment ledger; does not replace requirements or collaboration ownership |
| ruler-audit | Check whether measurement resolves the proposed change | RSI calibration/anchor | Distinct from method choice and ablation controls |
| scientific-plotting | Produce honest figures from actual outcomes | kaggle_plot and plot readiness | Rendering only; no independent result or automatic method acceptance |
| team-collaboration | Owners, review quorum, continuity and shared progress | team CLI/CAS/events/checkpoints/archive | Absorbs handoff; GitHub notification protocol does not imply deployed remote Codex receiver |
| technical-report | Write a requested report or approved delivery summary | RSI + source/evidence + explicit release path | Writing is local; publish only within current explicit authorization |

Explicit user removals: genui-scenarios, account-rename-visualizer, log-monitor-visualizer and standalone handoff. Continuity stays in team; live monitoring stays in log-monitor; account rename stays in provider-owned credential operations. Old persistence and frozen hosts are retained.

Host boundary: this chat currently reports no native Kaggle/Colab/Relax MCP tools in ALL_TOOLS. A real stdio subprocess or a skill appearing in the menu does not establish native Codex MCP loading. Installed1.37.2 only receives requested skill/brand/icon metadata; new1.39 runtime remains uninstalled pending cloud validation.

Cloud evidence: old1.38 v69 had370 passing tests and2136 checker checks. New1.39 v71 ran427 tests with one relay error and one brand failure plus8 checker failures. Those are preserved; the corrected cleanup/account/team revision requires a separate new cloud run.
