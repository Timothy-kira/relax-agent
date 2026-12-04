# 分布式执行与审阅协议：当前实现及接入边界

每台电脑上的 Codex 执行会话对应 worker。任务启动者显式指定一位或多位 leader
及 k-of-n 门槛，不默认仓库所有者为管理员。leader 的 review agent 审阅提交；
其编码工作使用不同 worker ID。GitHub 人类身份与 agent ID 分开，同一个账号
多个 agent 不增加审批票数。真实合入授权仍以 GitHub 原生权限、确切提交审批、
必需 CI 和明确合并授权为准。

## 固定目录与事件

已有共享入口是 `.kaggle-agent/team-tasks/<task-id>/task.json`，由现有 Contents
CAS 同步。新通知文件使用同目录 `events/<event-id>.json`。agent/work-item
视图从事件和 task 账本派生；本版本没有建立一套第二份任务或审批数据库。

事件字段固定为 schema_version、event_id、repo、task_id、sender、recipient、
kind、work_item、task_revision、sequence、source_binding、occurred_at、evidence。
sender 包含 agent_id、github_login 和 worker/reviewer 角色；source_binding
包含 head/base SHA、需求版本和政策版本。时间使用 UTC RFC3339，进度顺序依靠
task revision 和每个 sender 的 sequence，不依靠各电脑时钟。

`TeamEvents.emit` 是本地 hook 的持久 outbox 接口。相同事件 ID、相同内容不会
重复入队；相同 ID 不同内容会拒绝。它不执行共享文本，不调用模型、网络或云任务。
`receive` 供已经验证来源的适配器写 inbox；禁止把任意本地 actor 字符串视作
来自 GitHub 的真实身份。`read(after_cursor, limit)` 有界补读已持久接收的事件，
`pending(limit)` 给发送适配器读取 outbox。重新启动不会清除这两份记录。

review 通知只是通知，不能修改 task 中的 approvals 或代替原生 review。旧需求、
政策、候选或 task revision 的事件仍保留审计记录，但标记 stale。工作认领的
互斥继续由 task 的 revision CAS 处理；通知、超时或断线不能自动抢占已有 owner。

## 实时通道与真实未覆盖边界

GitHub 是可追溯的任务/源码/证据档案。低延迟通知与归档确认是两个状态：
`pending` 不表示对方收到，更不表示其执行成功。每条重要状态最终需要关联
可核查的 GitHub 版本引用；仅收到未经归档的快速通知不能越过审批或提交门禁。

最快路径需要一个实际可达的接收通道：GitHub webhook → 签名验证/去重队列 →
各设备已授权的本机 Codex 通路。队列消费者 `TeamEvents.receive_webhook` 验证
有界原始字节 HMAC，再检查已选择的仓库、分支和真实发布账号，只从推送的确切
commit 获取本任务固定目录中最多 32 个事件文件。它核对 Git blob SHA 和文件名
中的事件 ID，再调用已有 inbox 去重入口；失败保留 pending，显式重试只读补取。
原生 CLI `team events-webhook` 通过本地 payload 文件接入，secret 只从本机环境
`RELAX_AGENT_WEBHOOK_SECRET` 读取，不放入共享 JSON 或命令行参数。

外部 HTTP 接收端应先验证并持久入队、及时回应 GitHub，再异步运行这个队列
消费者，不能让 API 读取延迟阻塞 webhook HTTP 响应。当前只实现并测试该消费
边界，没有部署公网 HTTP 队列/长连接服务，也不证明不同用户的 Codex 可以互相调用。
GitHub webhook 重投递需按 delivery ID 去重；机器离线期间丢失的远端通知需要
部署的传输适配器按固定提交/游标补取，不等于本地 inbox 的补读能力。

当前未部署 relay/webhook，不声明零轮询跨机送达。本地 `team watch` 是明确
准备和启动的有限后台读取模式，模型不常驻轮询；它仍是后台 API 查询，并非
webhook 推送。不同设备的原生唤醒通路必须逐机授权和验证，不共享账号凭据、
本地绝对路径或私有聊天。已有台账写入适配器使用真实 GET /user 身份核对，
默认 PUT 已修为显式 `body=`，并有走真实默认 API/urllib 边界的回归。

性能验收需分别测 dispatch→receive、complete→review 及 GitHub durable-ack 的
p50/p95/p99，记录事件数、丢失、重复、重连时间和空闲模型调用数。网络断开、
不同地域和实际模型启动延迟单列，不能承诺 WAN 等于本地进程内调用。

## 返修与审批失效

review agent 的通知不自动写审批；工作者或 leader 仍调用当前 task API。
已完成工作项返修或替换制品后，依赖它的下游验证项改为 pending、清除旧制品并
递增工作项 revision，保留 owner 供其明确接手。旧 expected revision 的完成回执
被拒绝，不能把旧验证带进新候选。当前候选、CI 和审批同时失效；重新完成依赖、
提议确切候选并取得新的 k-of-n 票后，才能重新满足合并条件。

当前事件是通知协议和接收适配器，并非自动部署的跨机执行调度器。真实发件上传、
对方接收确认、本机 Codex 唤醒、修复执行、GitHub 原生 review/merge 是分别核实的
状态，不以其中一步代替全链路成功。

官方 Codex 的本机集成可使用 SDK 或 app-server 的 thread/turn 生命周期与通知；
它们不授予对另一用户电脑或已有聊天的访问权限。参考
[Codex integration layers](https://developers.openai.com/blog/codex-as-a-platform)。

## 品牌迁移

候选插件名为 Relax Agent，统一 CLI 为 `python -B mcp/relax_agent.py` 和
`bin/relax-agent.*`。Kaggle/Colab 保留云提供方名称；旧 `kaggle-cli`、MCP server
key `kaggle`、工具名和 `~/.kaggle-agent` 数据目录保留兼容，避免中断活跃回执。
新旧 manifest 名都由自定位 bootstrap 识别。旧安装缓存及冻结实验包未被修改。
GitHub 仓库目前仍是原 URL，未擅自公开源码或修改仓库可见性。仓库改名会涉及
远端 URL、marketplace source、徽章和安装更新，须由发布负责人统一迁移。

官方依据：[GitHub webhooks](https://docs.github.com/en/webhooks/about-webhooks)、
[投递与去重建议](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)、
[OpenAI 插件打包与 hooks 信任边界](https://developers.openai.com/plugins/build/plugins)。
本地只做静态检查；实际回归结果以新云端冻结包为准。
