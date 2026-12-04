# Capability boundaries and verification

Skills, MCP handlers, CLI commands and event monitors are different entry points. A command working through a terminal does not mean its MCP tool is loaded in the current Codex chat. The local manifest declares a stdio server and skill directory; installation/enabling and the chat's actual tool inventory must also be checked. Restart or reload through the supported host UI when necessary; do not invent or silently rewrite host configuration.

| Capability | Actual entry | Meaningful verification | Evidence and boundary |
|---|---|---|---|
| Bundled skill discovery | Manifest `skills` directory; each `SKILL.md`; existing relationship graph | Repository checker validates paths, manifest count, graph and rendered category links | A visible skill is instructions; it does not prove an MCP connection |
| MCP stdio | Manifest MCP mapping → Python server → `tools/list`/`tools/call` | `test_capability_stdio.py` starts the real server, lists tools, safely writes and reads an isolated task constraint, then performs bounded topic search | Pending new cloud package; no external account or destructive operation |
| Task contract | `task-checklist`, `kaggle_task_checklist`, declaration `recipe.taskChecklist` | Behavior regressions verify legacy reads, immutable revisions, source/version/stages and pinned old declarations | v68 snapshot covers existing contracts; new source changes require new evidence |
| Topic retrieval | `topics`, `kaggle_topic_skills`, three topic workflow skills | Actual candidate/audit/search/version/privacy/relationship behavior plus real CLI route | Candidates hidden from search; context matches never become universal proof |
| Run recovery | `runs`, exact saved receipts and read-only background owner | Typed weak network, original deadlines, restart, process identity, unknown occupancy and terminal handling regressions | No task execution, new allocation or Save replay in recovery |
| Shared tasks | `team`, existing GitHub CAS adapter and watch | Task/quorum/stale candidate/offline/unknown PUT readback regressions; real default adapter tested with only urllib I/O mocked | Never simulate a GitHub APPROVED review or claim control of another user's chat |
| Current-chat event | Existing native event adapter + persistent stage-watch | Real event receipts for exact v66, v67 and v68 watches reached the active chat | This proves this local authorized adapter; other machines/chats require their own verified route |
| Kaggle execution | Official CLI through guarded exact-account provider wrapper | Actual private CPU submissions with saved exact numeric kernel ID/version; independent audits verify outputs | Unknown Save is never replayed; tests do not publish/delete real resources |
| Colab execution | `colab` CLI wrapper and persistent jobs | Lifecycle, identity, bounded recovery and hardware receipt regressions | CLI capability does not imply a Colab MCP tool is loaded |
| Long-term archive | Explicit GitHub archive adapter | Hash-bound upload/readback/cache behavior in separate tests | Upload needs authorization; secrets remain local; pending module acceptance is not a deployed cloud service |

The current chat's inventory on 2026-11-08 contained the plugin's skills but no native Kaggle/Colab tool names. Local configuration marks the installed plugin enabled, but its cached version and this working source differ. Treat native in-chat MCP exposure as **not established** until a refreshed chat actually lists and calls the tool. Direct stdio verification and CLI remain separately testable. Do not report a source checkout as an installed upgrade.

Background monitors own normal waiting, typed bounded retries, deduplicated persisted events and fixed wall budgets. A model reads only meaningful terminal/error events or a user-requested snapshot. Local toast, process spawn, App acceptance and actual current-chat event delivery are distinct facts. Review extraction writes a durable candidate request with zero automatic model calls; a restart cannot repeatedly dispatch it.

Destructive actions (publication, deletion, account removal, uncertain write replay) are not exercised against live services just to fill a matrix. Their guarded paths are checked with isolated transport fixtures; real service coverage and unavailable native hooks are stated explicitly.

Official packaging and skill semantics: [Package your plugin](https://developers.openai.com/plugins/build/plugins), [Skills](https://developers.openai.com/plugins/concepts/skills). Source inspection and runtime receipts must still establish this installation's actual capabilities.
