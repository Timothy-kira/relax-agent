# MiniMax Code 程序化工具调用

启用 PTC 的 MiniMax Code 会话提供原生 `run_code`。在当前回合的工具清单中查找 Relax Agent 的 MCP 工具，按列出的名称在程序内调用。工具名含连字符时，用方括号访问。新版 CLI 可用 `mcode exec --ptc` 为新建会话启用该模式。CLI 0.6.3 没有此开关，桌面 App 的会话模式独立于 CLI 版本。[官方 PTC 说明](https://github.com/MiniMax-AI/minimax-code/blob/009354d72657d021b5b7492e1783f8fba702e9b6/docs/tui-capabilities.md#programmatic-tool-calling)

例如，在 `run_code` 的 `code` 中读取一个已有监控的状态。将 `your-watch-id` 替换为准备阶段返回的监控 ID。如果宿主给出的 MCP 工具名有不同前缀，使用当前清单里的完整名称。

```javascript
const result = await tools["mcp__relax-agent__kaggle_stage_watch"]({
  action: "status",
  watch_id: "your-watch-id"
});
if (result.isError) return result.error;
const watch = result.data?.state ? result.data : JSON.parse(result.output);
return { phase: watch.state.phase, terminal: watch.state.terminal };
```

创建监控时，先用 `action: "prepare"` 提交已获授权的会话 ID、进度文件和触发条件。MiniMax 使用原会话的绝对工作区路径，可在 `config.workspace` 或授权回执的 `workspace` 提供。工具自动识别当前宿主并冻结路由。可选的 `config.delivery_host` 用于校验预期宿主。启动时将准备结果中的 `config_sha256` 作为 `expected_config_sha256` 传给 `action: "start"`。准备、启动和状态查询均沿用同一 MCP 工具。

后台脚本负责等待。事件命中后，查看该事件独立保存的宿主投递回执。一次成功的 `run_code` 说明前台程序已执行，事件是否被宿主接收、是否在对话中可见，分别依据对应回执确认。
