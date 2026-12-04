# kaggle-agent for Claude Code

The Claude Code entry points for the Kaggle Agent plugin.

| File | What it does |
|---|---|
| `.claude-plugin/plugin.json` | the Claude Code manifest; discovers the shared `skills/` directory and declares the server inline |
| `.claude-plugin/plugin.json` → `mcpServers` | starts `mcp/kaggle_server.py` of *this* copy directly (since 1.37.1 `agent_server.py` also prefers its own package, but going straight to the server keeps this copy independent of the MiniMax search entirely) |
| `hooks/hooks.json` + `claude/host_context.py` | SessionStart: puts `claude/HOST.md` in the session, the mapping from the skills' MiniMax wording (`ask_user`, `task`, genui widgets, the `kaggle` alias) to Claude Code |
| `claude/call_tool.py` | `mcp/call_tool.py` pinned to this copy, for subagents that do not get the MCP tools |

## Install

Add the repository to your Claude Code marketplace and enable the plugin. The files above
provide the manifest, server entry point, and host mapping.

## Coexisting with MiniMax Code

- Accounts and tokens are shared: both read and write `~/.kaggle-agent/`.
- Handoffs, the experiment tree and local runs also live under `~/.kaggle-agent/`, so work started
  in one host can be picked up in the other.
- The MiniMax install, its git checkout and `~/.minimax/bin/kaggle.cmd` are not modified.

## Updating from upstream

```bash
git -C ~/claude-plugins/kaggle-agent fetch origin
git -C ~/claude-plugins/kaggle-agent merge origin/main
```

Then bump `version` in `.claude-plugin/plugin.json` to the new `.minimax-plugin/plugin.json`
version, and restart Claude Code so it reloads the plugin.
