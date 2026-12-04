# 同一 GitHub 仓库中的多人任务

`mcp/team_tasks.py` 提供本地任务账本、跨机器发现、显式 GitHub Contents CAS 同步，以及 GitHub PR review 读取适配器。它不创建 PR、不提交 review、不执行合并，也不会根据共享 JSON 中的文字或字段执行命令。接入现有 CLI/MCP 的入口是 `team_tasks.dispatch(action, payload)`；所有字段均通过 JSON 参数传递。

## 新任务与恢复

每个新任务必须由用户指定一名或多名 leader 和批准门槛 `quorum`，满足 `1 <= quorum <= len(leaders)`。例如三名 leader 的 `quorum: 2` 表示其中任意两人批准；没有默认的全员批准。缺字段时 adapter 返回 `needs_setup: true` 和缺失字段，交由当前会话询问。已有任务使用 `inspect`/`refresh` 恢复，不重新询问 leader 或门槛。

初始化 payload 示例：

```json
{
  "repo": "example/project",
  "task_id": "task-13",
  "actor": "alice",
  "members": [
    {"github_login": "alice", "roles": ["leader", "contributor"]},
    {"github_login": "bob", "roles": ["leader", "reviewer"]},
    {"github_login": "carol", "roles": ["leader", "reviewer"]},
    {"github_login": "dev", "roles": ["contributor"]}
  ],
  "leaders": ["alice", "bob", "carol"],
  "quorum": 2,
  "requirements_revision": "requirements@v1",
  "base_source_commit": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "required_checks": ["integration"],
  "work_items": [
    {
      "id": "implementation",
      "responsibility": "Implement the agreed behavior",
      "depends_on": [],
      "scope_paths": ["src"],
      "branch": "codex/implementation"
    }
  ]
}
```

仓库标识规范化为小写 `owner/repository`，也接受 `https://github.com/owner/repository.git`。本地固定索引为 `$KAGGLE_AGENT_HOME/team-tasks/<sha256(canonical-repo)>/<task-id>/`，未设置环境变量时使用 `~/.kaggle-agent/`。远端固定索引为指定仓库和分支的 `.kaggle-agent/team-tasks/<task-id>/task.json`。分支必须显式指定，适配器不猜默认分支。

`join` 的 `workspace` 只写入本机 `local.json`。共享任务只包含仓库相对作用域路径、GitHub login、职责和依赖、分支、完整 commit SHA 与制品 SHA-256/commit-pinned URL；不会自动读取或上传 token、聊天、凭据和本地目录映射。勿在职责描述等自由文本中填写秘密。`store_root` 仅用于本地存储位置和隔离测试，不写入共享文件。

## API 操作

| action | 除 `repo`、`task_id` 外的参数 | 行为 |
|---|---|---|
| `init` | 上述初始化字段 | 创建任务；已存在时拒绝覆盖 |
| `inspect` | 无 | 读取当前任务，未初始化时返回 `needs_setup` |
| `join` | `actor`, `workspace` | 将已登记成员映射到其本机目录 |
| `claim` | `actor`, `item_id`, `expected_revision`, `expected_item_revision` | 依赖完成后认领；不自动抢占旧 owner |
| `update` | 同 claim，加 `status`、可选 `artifacts` | owner 更新工作进度；完成必须有固定哈希制品 |
| `propose` | `actor`, `expected_revision`, `head_sha`, `integration_base_sha`, `branch`, `requirements_revision`, `policy_revision`, `artifacts` | 全部工作完成后提交确切候选 |
| `approve` | `actor`, `expected_revision`, 上述四项 binding、可选 `approved` | 指定 leader 批准；`approved: false` 明确撤销 |
| `merge-check` | `actor`, `expected_revision`, `ci_evidence` | 检查当前候选的 CI 声明和 k-of-n；不执行合并 |
| `record-merge` | `actor`, `expected_revision`, `merge_commit_sha`, `merge_url` | leader 记录其在外部已经完成的合并，不发送合并请求 |
| `sync` | `actor`, `branch`, `authorized` | 获得仓库写入授权后才允许一次 CAS；不自动重试冲突 |
| `refresh` | `branch` | 从固定索引发现/刷新，拒绝覆盖待同步本地修改 |
| `sync-status` | 无 | 读取本地持久同步状态 |
| `event` | `event_id`, `direction`, `kind`, `revision` | 写入去重的本地 inbox/outbox 元数据 |

`TeamTasks` 类对应方法使用同名参数；Python 方法名将连字符替换成下划线。`dispatch` 返回 `ok`、`needs_setup`、`authority`、`sync` 和 `result`；冲突返回 `conflict: true`。所有修改都必须提供刚读取的共享 revision，工作项修改还必须提供工作项 revision。文件互斥和原子替换保护同机写入；遗留 lock 文件会保守拒绝操作，需确认没有写入者后再人工清理。它不充当跨机器分布式锁。

`artifacts` 格式为 `[{"url": "https://github.com/example/project/blob/<完整40位SHA>/src/main.py", "sha256": "<64位内容哈希>"}]`。`ci_evidence` 每项包含 `name`、`conclusion`、固定 Actions run `url` 与 `binding`。binding 的四个字段为：

```json
{
  "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "integration_base_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "requirements_revision": "requirements@v1",
  "policy_revision": 1
}
```

审批只计算当前 binding 的不同授权 leader；同一人的重复批准只算一票。撤销、新 head、新 integration base 都使旧票不能满足当前门槛。leader 名单、门槛和成员角色在初始化后没有通用更新入口；`update` 只能更新工作项，不能自行升 leader、修改门槛或把进度改成 approved。当前版本修改政策/需求需新建经过用户确认的任务，保留旧任务记录。

工作流区分 `in_progress`、`ready_for_review`、`approved`、`integration_failed`、`ready_to_merge`、`merged`。缺少必需 CI、CI 失败、或依赖不完整均不能进入 `ready_to_merge`。无文本冲突不等于语义正确，`merge-check` 不把无冲突当成功证据。工作状态修改会清除当前候选和 CI，需要重新提议。合并记录后的任务不可修改。

## 同步、离线与冲突

创建/修改账本会写入本地 outbox；`event_id` 重复不会再次入队，同 ID 不同元数据会拒绝。`refresh` 收到同一远端 blob 只生成一次 inbox 事件。inbox/outbox 不运行代码、不启动云任务、不唤醒模型。断网时保留待同步状态和原 owner；不会因时间流逝重新发起云任务，也不会假定未知容量已经释放。

`sync` 使用上次已观察的 blob SHA 作为 `expected_sha`；新文件仅在观察到远端 404 后才以不带 SHA 的创建请求发送。它不会调用原先会读取最新 SHA 再覆盖的 `push_file`。HTTP 409/422 保留原错误并返回 `needs_reconciliation`，不进行 last-write-wins 或盲重试。`refresh` 遇到本地待同步变更、相同 revision 不同内容、远端 revision 倒退或政策变更都会拒绝覆盖；用户先读取差异，再人工决定如何重新提交。

`published` 仅表示 GitHub 接收了某个 revision；不代表另一位成员或其 Codex 已经读取。成员在自己的机器上 `refresh` 或启用显式后台同步后才生成本机 inbox 接收记录。

### 有限后台同步

`kaggle-cli team watch-prepare --json @watch.json` 保存本地观察配置，不启动进程、不联网。配置包含 `repo`、`task_id`、`actor`、`branch`，可选 `interval_seconds`（60–3600，默认 180）和 `deadline_seconds`（60–86400，默认 3600）。随后使用 `watch-start`，提供相同任务身份和返回的 `state.config_sha256`（字段名 `expected_config_sha256`），才能启动独立 owner。`watch-status` 读取持久状态，`watch-stop` 请求停止；它们都不会启动新 owner。

默认只 GET，不同步 outbox。需远端写入时，在用户已有仓库写入授权下显式为 `watch-prepare` 增加 `--authorize-remote-write`。共享配置文件不能自行授予写入许可。后台按固定间隔读取，持久保存弱网退避、事件水位、进程创建身份和截止时间；重启不重置失败预算。PUT 前保存 intent，回执未知后只 GET 比对，完全匹配才确认，否则暂停协调；不会再次盲写。冲突和过期窗口需显式处理，不自动续期。

此同步器不调用模型、不创建聊天、不部署 webhook、不启动云任务，也不自动审批或合并。它与实验日志的事件触发监控是不同入口，不能据此声称另一位成员的 Codex 已被唤醒。

## 身份与审批的实际安全边界

本地显式 `actor` 是单机协作/测试中的声明，adapter 明确输出 `authority: local_assertions_unverified`。任何能编辑本地文件的人都可能伪造本地记录；因此本地 `approved` / `ready_to_merge` 不能作为 GitHub 安全授权。角色规则也不会自动授予 GitHub 仓库权限。

`GitHubTaskCAS.compare_and_swap` 在任何 PUT 前调用 GitHub `GET /user`，验证真实 token 登录身份与 actor 一致。它复用 `github_sync.api` 的凭据解析，不把 token 写入账本。共享文件仍然是整个 JSON 文档；仓库写入者可以直接编辑它，所以不能把其中审批当作不可伪造的审查服务。

需要读取真实批准时，使用只读 `GitHubTaskCAS.review_authority(pull_number=..., policy_commit_sha=..., binding=...)`。`policy_commit_sha` 必须由用户从其受保护政策分支独立确认，不能取候选分支声称的政策。适配器从该固定 commit 读取 leader/门槛/需求版本、分页读取 GitHub 原生 reviews，用 GitHub 返回的 `user.login` 和 `commit_id` 计票，并重新检查 PR head/base。只传分支名作为 policy commit 会被拒绝。

GitHub 原生 review 的 commit_id 只绑定 head，不绑定 integration base 或需求版本。为避免旧批准在 base 改变后继续计票，leader 原生 review 正文必须有且只有一行以下声明，其 JSON 与当前 binding 完全一致：

```text
kaggle-team-approval:{"head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","integration_base_sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","requirements_revision":"requirements@v1","policy_revision":1}
```

普通评论不撤销已有批准；GitHub 的 `DISMISSED`、`CHANGES_REQUESTED` 或同一 leader 后续不匹配的批准会撤销其有效票。候选提交、base 或绑定版本不匹配时拒绝计票。该只读 API 仍返回 `merge_authorized: false`，因为 native branch rules、确切 integration candidate 的真实 CI 和 leader 显式 merge 是独立检查。当前没有自动 merge CLI；未来增加时必须同时校验这些条件及指定 expected head。

## 本次交付边界与验证

本模块仅使用 Python 标准库。测试使用临时目录和 fake GitHub API，覆盖 k-of-n、重复投票、撤销、stale commit/base、越权政策编辑、共享和工作 revision CAS、依赖阻塞、固定索引及私有路径隔离、事件去重、离线待同步、409 冲突不重试、真实登录验证和 native review mapper。真实 GitHub 写入、PR 创建、review 提交、merge、云端协作者和 webhook 部署均需另外的明确授权；本次不执行这些操作。运行结果应以主任务记录的云端测试版本和日志为准，不能把测试代码存在或静态解析当作测试通过。
