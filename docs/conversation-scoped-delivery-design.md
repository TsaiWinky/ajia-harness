# 会话定向任务投递架构设计与实施方案

本文记录设计时的仓库基线 `ec1ada2`，源码链接指向[对应的公开快照](https://github.com/TsaiWinky/ajia-harness/tree/8fbb7316c09aa54b32cceca9488250a13f63d2f2)。目标链路为 **会话 A 派单时绑定归属 → daemon 将任务跃迁与 Outbox 事件一并持久化 → Sidecar 定向唤醒 A → A 下次调用模型前由 PreInvocation Hook 补投未确认事件**。`wait_cli_task` 继续为无通知能力的宿主提供主动查询兜底。

## 1. 背景、双会话实测基线与设计边界

**正确性优先于效率。A 派单，结果只回 A。A 暂时收不到就保留待投递，B 绝不收到续推消息。** 为此可以增加一次往返。审批权限与通知归属分别校验。同一用户可以在 B 中处理 A 的任务，任务详情和审批回执仍可显示在 B 的控制塔里。

**当前分支已在真实双会话中复现串线。** A 调用 `start_cli_task` 后未调用 `wait_cli_task`，关闭 A 的侧边栏，再切到 B 并在 B 的侧边栏批准任务。B 收到续推消息，A 保持静默。源码中，`createBriefViewState` 在无选择和提示时把 `notifyAfterMerge` 默认设为 `true`。`renderPendingApproval` 的审批回调在 RPC 成功后直接调用 `cb.host.sendConversationMessage`，`HostBridge` 再调用挂载它的 `app.sendMessage`，请求只带内容和角色，无法指定收件会话。这条路径独立于 watcher。 [简报默认值](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/views/brief.ts#L196) · [审批后发送](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/views/brief.ts#L1178) · [HostBridge.sendConversationMessage](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/host.ts#L68)

现有 watcher 也依赖面板。`open_harness_ui(watch=true)` 返回 `watch_id`，面板的 `armPaneWatch` 启动 `TaskWatches`，模型再用 `wait_cli_task(watch_id=...)` 完成交接。`app_watch_task` 经 daemon `POST /tasks/{task_id}/watch-notice` 调用 `TaskEngine.claim_watch_notice`，以任务状态、阶段开始时间、审批单 ID 构成的跃迁元组记录首个 `client_id`。`client_id` 由面板随机生成。`_watch_notices` 只在内存中，缺少归属、租约与确认，重启后丢失认领记录。watcher 对 `human_merged` 跳过通知，这解释了人工合入为何依赖简报的直接发送路径。 [打开面板并返回票据](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L1143) · [面板启动 watcher](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/main.ts#L81) · [wait 确认旧交接](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L990) · [MCP watcher 转发](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L1164) · [daemon 认领](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L814) · [内存表](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L268) · [认领规则](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1376) · [面板发送与人工合入例外](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/task_watch.ts#L65)

**禁止在 `open_harness_ui` 返回前等待 `watch_id` 握手。** Antigravity 在工具调用完成后才打开侧边栏。冷启动时扣住工具结果等待面板回执，面板又在等工具结束才能挂载，两边会死锁。面板打开、关闭或重挂载均与新投递链路解耦。`open_harness_ui` 继续返回视图数据，通知的绑定和确认分别发生在派单及收件阶段。

## 2. 派单时绑定会话 A

Antigravity 插件注册 `PreToolUse`。Hook 从宿主 stdin 顶层读取真实 `conversationId`，仅在识别出 `ajia-harness` 的 `start_cli_task` 时注入归属。对于惰性加载的 `call_mcp_tool`，应先检查 `toolCall.args.ServerName` 和 `ToolName`，再复制完整的 `toolCall.args.Arguments`，最后在副本中覆写保留字段。`PreToolUse.overwrite` 只对 `toolCall.args` 做顶层浅合并。若 `overwrite.Arguments` 只带归属字段，整个原来的 `Arguments` 都会被替换，`prompt`、`repo_root`、`depends_on`、`review_policy` 和施工契约等参数会丢失。把归属写在包装对象顶层也无法传给 MCP 工具。以下示意采用第 6 节实测确认的包装形态。 [Antigravity Hook 输入和覆盖协议](https://antigravity.google/docs/hooks/#pretooluse) · [Antigravity 工具命名和包装参数](https://antigravity.google/docs/hooks/#system-and-execution)

```text
decision = "allow"
overwrite = {
  "Arguments": {
    ...toolCall.args.Arguments,
    "origin_conversation_id": stdin.conversationId,
    "origin_binding_ticket": daemon 签发的短时派单凭据
  }
}
```

若探针确认宿主会发出直连 MCP 工具名，则对该工具的顶层参数注入同样的保留字段。其他工具调用原样放行。凭据由可信本地 Hook 经受限接口申请，绑定 `conversationId`、插件宿主实例、工具名、业务参数摘要、过期时间和一次性随机数。daemon 只保存随机凭据的摘要，并在创建任务的同一持久化提交中记录凭据消费结果。有效期内同一凭据和请求的传输重试返回原任务，过期和异参重放均拒绝。普通 MCP 调用方、审批面板和任务查询接口拿不到签发凭据。原始 `origin_conversation_id` 只有在凭据验证通过时成为路由依据，凭据也须从现有 MCP 参数日志中剔除。这里的信任边界是受信任的本机插件运行身份。 [server.on_call_tool 参数解析](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L930) · [参数日志位置](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L968)

插件当前使用 Mode B。`server.py` 的 `build_tools` 为派单工具声明参数，`on_call_tool` 在 Mode B 组装字段并 `POST /cli-tasks`。该分支须显式透传两个保留字段。daemon `do_POST` 继续校验业务参数，独立校验归属凭据，并把验证后的归属交给 `TaskEngine.start_cli_task`。引擎在首次 `_save_state()` 将 `origin_conversation_id` 和宿主范围随 `TaskRecord` 持久化，`_load_state()` 用可空字段恢复。返工、恢复和审批沿用原绑定，审批者身份、模型传参和旧记录都无法改写它。 [插件 Mode B 配置](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_config.json#L3) · [派单工具定义](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L503) · [Mode B 转发](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L1525) · [daemon 派单入口](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L987) · [daemon 调用引擎](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L1021) · [TaskRecord](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L121) · [入队落盘](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L543) · [加载状态](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L273)

无 Hook、缺失或未知宿主输入形态时照常派单，记录无绑定并使用 `wait_cli_task`。有明确派单凭据但校验失败时返回错误，避免调用者误以为任务已绑定。Mode A 当前创建无状态文件的进程内引擎，同样采用查询兜底，直到具备等价的持久化能力。 [Mode A 初始化](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L879)

## 3. 持久化 Outbox 数据模型与状态机

Outbox 由 daemon 单写者持有，与任务使用同一份 `daemon_state.json`。在 `TaskEngine._lock` 内创建用于通知的任务事件及 Outbox 条目，连同跃迁后的 `TaskRecord` 由一次 `_save_state()` 提交。复用现有的临时文件和 `os.replace`，实现时同步临时文件及替换后的父目录。读取、认领和唤醒消费者须以成功提交为界。落盘失败时恢复已提交视图，提交结果不确定时先重读判定，无法判定则停止认领并报告故障。提交成功后才唤醒条件变量并执行事件日志回调。外部日志和前端轮询不得充当 Outbox 生产者。首次升级读取旧版状态时，Outbox 默认为空，旧任务保留无绑定状态。 [daemon 状态文件](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L1204) · [TaskEngine._save_state](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L417) · [TaskEngine._emit](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L439)

daemon 启动时解析状态文件的实际路径，并在读取快照或轮换凭据前，对同目录的 `<状态文件名>.lock` 取得非阻塞的排他锁。端口和 PID 文件不同也不能共用一份状态文件。锁使用独立文件，因此状态快照的原子替换不会改变锁的作用对象。锁文件保留在磁盘上，daemon 在停止调度、封闭旧引擎写入口并关闭服务后释放文件描述符。

CLI 子进程启动后，若写入 PID、流式事件或执行收尾状态失败，先终止进程组并等待直接子进程退出，再解除登记。状态文件保留最近一次成功提交的轮次和工作区。daemon 重启后按现有恢复流程处理失去进程的任务，保留已落盘的派单归属和 Outbox 条目。

| 字段 | 约束 |
| --- | --- |
| `event_id`、`task_id`、`task_event_seq`、`event_kind` | `event_id = "v1:" + task_id + ":" + 十进制 task_event_seq`。使用已持久化的任务事件序号，同一语义跃迁固定选择一个源事件。审批重试、续租、切换通道和重启均沿用同一 ID。新轮次的真实跃迁使用新序号。 |
| `origin_conversation_id`、`origin_host_scope` | 由任务绑定复制，写入后固定。只有已验证绑定的任务才产生定向投递条目。 |
| `payload`、`created_at` | 保存有版本的最小通知快照，包括状态、审批或轮次标识及受控的摘要。审批指引、任务输出和 diff 通过现有查询读取。 |
| `state`、`attempt_count`、`next_attempt_at`、`last_error` | `state` 取 `pending`、`claimed`、`acked`。按通道记录退避时间，以便 Sidecar 故障期间 Hook 仍能补投。 |
| `claim_channel`、`claim_token`、`lease_expires_at`、`attempt_id` | 每次认领签发新的私有租约令牌和可出现在通知中的尝试标记。daemon 使用自身时钟判断到期，续租、退回和确认均须匹配当前令牌。保留已发尝试标记供收讫校验。 |
| `acked_at`、`ack_channel`、`ack_evidence` | 保存确认时间、来源和收讫依据。`acked` 是持久化终态，对外状态可显示为 `delivered`。 |

事件策略包括待审批、审批批准、返工排队、拒绝、放行审查、普通完成、失败、取消及审批过期。回退操作若产生新的审批单或排队返工，同样选择对应的后端跃迁事件。批准合入时，`finalize_cli_approval` 连续写 `approval_granted` 与 `completed`，只由前者产生该次续推。自动合入同样只选一条规范事件。已完成合入的审批重放会返回保存的结果，沿用原事件。合入失败且审批仍可继续时只记录失败，禁止生成「已合入」。状态文件的原子提交覆盖任务记录与 Outbox。Git 合入在 `finalize_cli_approval` 前执行，若未来要覆盖 Git 已成功但任务状态尚未落盘的崩溃窗口，须先用审批 ID 与提交证据对账，再补写一次跃迁与 Outbox。 [待审批](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1129) · [人工合入与重放](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/cli_orchestrator.py#L309) · [合入落盘](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1653) · [自动合入](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1175) · [返工](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1691) · [拒绝](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1743) · [放行审查](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1612) · [审批过期](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1595)

```text
任务跃迁落盘 → pending → claimed（持久化租约）→ acked / delivered
                           └─ 失败、取消或租约超时 → pending → 重新认领
```

daemon 在同一锁下按宿主范围与会话筛选候选，优先取到期可投递的较早事件，原子地认领并保存后才返回。Sidecar 与 Hook 共用一份租约。`ack` 是比较并更新操作，核对收件会话、`event_id`、当前 `claim_token` 和成功凭证。同一有效确认重放返回成功，过期令牌无法覆盖新租约。**取出事件时严禁标记 `delivered`。** 进程退出或确认丢失时，租约到期后重投原事件。任务清理不得删除未确认事件或其必要查询信息，可在未确认时延后清除对应任务记录。已确认条目清理后也须保留可覆盖重试范围的去重键。 [现有任务清理入口](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1453)

传输采用至少一次语义。宿主收到消息后到 daemon 保存确认前存在崩溃窗口，同一 `event_id` 的模型通知可能重投。`accept_cli_task_notice(event_id, attempt_id)` 验证 A 的宿主身份与已发尝试标记，在同一提交内按 `(origin_host_scope, origin_conversation_id, event_id)` 唯一写入收件记录和一条续推意图，重放返回原有记录。即使 A 在租约到期后才收讫，可信的收件记录仍可用于后续核销。daemon 在下次认领时检查该记录，已经收讫的条目直接核销并跳过发送。

投递确认与续推执行分别记账。所有由通知自动触发的变更都从持久化意图发起，执行前复查当前审批 ID、轮次和状态，防止迟到的旧通知触发失效操作。下游以 `event_id` 或 `(event_id, action_kind)` 做幂等键。同库操作在执行时原子去重，跨系统操作须由下游支持同键重试或通过可验证结果对账。未经入口验证的通知文本只用于提示和查询。模型记忆、提示词和 `get_cli_task` 的游标均无法保证去重。对无法幂等或对账的外部动作保留人工决策，避免消息重放触发第二次执行。

## 4. 面板解耦与只读查询保护

手动打开侧栏时启动参数为 `{}`，全页控制塔也可能脱离会话。`HARNESS_PANE_META` 同时声明 `aux_pane` 与 `global`，`main.ts` 根据工具参数、`task_id` 和视图选择简报或控制塔，无归属凭据。`canMessage()` 只表示宿主支持发送。面板禁止从挂载位置、审批者、URL、`client_id` 或 `watch_id` 推断收件会话。 [MCP App 入口元数据](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L77) · [main.ts 工具输入处理](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/main.ts#L461) · [宿主能力判断](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/host.ts#L56)

B 点批准、返工、拒绝或放行审查时，面板只发审批 RPC 并显示操作反馈。现有 MCP App 使用 `app_resolve_approval`，Mode B 调 daemon `/api/approve`，独立 Web 控制塔也调用该审批 API。由 `CliTaskDispatcher.resolve_approval` 驱动引擎，后端按落盘跃迁生成事件，收件人来自 `TaskRecord.origin_conversation_id`。收敛简报的审批及回退发送分支和 watcher 的主动发送、关闭交回提示，保留界面刷新所需的只读轮询。审批成功与通知确认独立显示。 [MCP App 与独立 Web 的审批 RPC](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/rpc.ts#L142) · [独立 Web 审批](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/rpc.ts#L288) · [server 审批转发](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L1299) · [daemon 调度审批](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L922) · [审批编排](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/cli_orchestrator.py#L223) · [简报回退发送](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/views/brief.ts#L960) · [面板 teardown](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/main.ts#L573) · [watcher.handBack](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/src/task_watch.ts#L46)

`get_cli_task` 和 `wait_cli_task` 严格保持只读，包括身份未验证、尚未确认 A 收到事件、以及 A 自己发起查询的情况。返回状态快照和 `after_seq` 之后的业务事件即可。查询不认领、不确认、不清空待投递项，`after_seq` 只过滤任务事件。当前 Mode B 两者已通过 `GET /tasks/{id}` 分别读快照或长等，`wait_cli_task(watch_id=...)` 还可能修改进程内旧票据。迁移后旧参数可接收，但落回普通只读等待，不再生成 `background_wait=true`。任何确认都走独立受信任接口。审批令牌与 Web 会话只能证明审批权限，不授予 Outbox 投递权限。 [get_cli_task 转发](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L1580) · [wait_cli_task](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L976) · [daemon 查询分支](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/daemon.py#L540) · [TaskEngine.get_task](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1390) · [TaskEngine.wait_for_task](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/task_engine.py#L1398)

## 5. 双通道投递与主动查询兜底

Sidecar 与 Hook 通过本机 daemon 的独立投递接口执行 `claim`、`ack`、`nack`。接口仅接受对应通道的本机凭据。Sidecar 领取实例范围内可投递事件，Hook 通过受信任的本机调用声明宿主提供的当前会话。按 daemon 实际绑定地址与插件持久化目录发现实例，避免操作到另一实例。浏览器、MCP 工具普通参数及审批凭据不具备这些权限。监控记录 `event_id`、通道、重试和确认结果，避免输出凭据或完整会话内容。

### 阶段 1 本机接口

以下接口均为 `POST /internal/outbox/<操作>`，使用 JSON 请求体和 `X-Harness-Delivery-Token` 请求头。daemon 在状态文件旁生成权限为 `0600` 的 `<状态文件主名>.delivery-credentials.json`，其中 `tokens.hook` 与 `tokens.sidecar` 独立并随进程启动轮换。`origin_host_scope` 由状态文件的绝对实际路径确定，同一路径重启时保持原值。客户端可在请求体提供该值以检查目标 daemon。通道凭据的信任边界是可以读取此文件的本机运行身份，Hook 须使用宿主提供的会话 ID。审批凭据、Web 会话和普通 MCP 参数没有签发或投递权限。

| 操作 | 凭据 | 请求与结果 |
| --- | --- | --- |
| `binding-ticket` | Hook | 提交 `conversation_id`、`tool_name=start_cli_task` 与原始 `arguments` 对象。返回有效期为 300 秒的 `origin_binding_ticket` 和 `origin_host_scope`。 |
| `claim` | Hook 或 Sidecar | Hook 须提交 `conversation_id`，Sidecar 可省略以扫描当前宿主范围。返回一条有效期为 120 秒的事件租约，或 `event: null`。Hook 认领时另返回 `notice_card` 与 `should_display_markdown`。若已有可信收件，直接核销该事件并继续查找。 |
| `display-notices` | Hook | 必须提交 `origin_host_scope` 与 `conversation_id`。返回最多三条仍处于 Sidecar 租约内、未收讫且未展示的事件，并原子记录 `user_markdown_displayed`。租约和收件记录独立处理。 |
| `ack` | Hook 或 Sidecar | 提交 `conversation_id`、`event_id`、`claim_token`。当前租约须有已落盘的可信收件。成功回执可用原确认令牌重放。 |
| `nack` | Hook 或 Sidecar | 提交与 `ack` 相同的字段及 `error`。撤销租约并返回本通道的 `next_attempt_at`。 |
| `accept-notice` | Hook | 提交 `conversation_id`、`event_id`、`attempt_id`。返回同一事件的收件、续推意图和 `notice_card`，收件匹配当前有效尝试时同时核销。 |

阶段 1 只提供存储和本机接口，暂不运行新 Hook 或 Sidecar 消费者。续推意图以 `pending` 落盘，后续阶段接入执行。已确认条目保留收件及租约去重键，终态任务在所有通知确认且派单凭据过期后可清理。有待重试的资源清理时也保留相应任务记录。旧面板审批后直发分支由阶段 2 处理。

### 5.1 主通道：用户显式启用的插件 Sidecar

插件通过 `sidecars/conversation-delivery/sidecar.json` 注册 `ajia-harness/conversation-delivery`，宿主默认关闭。执行探针或灰度时，用户可在 `~/.gemini/config/config.json` 的 `sidecars` 对象中显式启用。灰度使用通过探针 A 双会话验收的模式。 [Sidecar 配置、启用和 agentapi](https://antigravity.google/docs/sidecars/)

```json
{
  "sidecars": {
    "ajia-harness/conversation-delivery": {"enabled": true}
  }
}
```

- 每轮按 `PLUGIN_DATA`、`AJIA_HARNESS_DATA_DIR`、插件根目录的优先级读取 `runtime/daemon_state.delivery-credentials.json`，验证状态文件所属范围、loopback HTTP 地址和独立 Sidecar 凭据。认领请求省略 `conversation_id` 以扫描当前宿主范围。收到 `403` 时重读凭据，凭据变化后重试一次。连接失败后退避并在下一轮重读。无事件时随机等候 1–2 秒，轮询错误采用 2–30 秒的带抖动指数退避。`SIGTERM` 或 `SIGINT` 可中断轮询并退出。
- 认领后校验事件及收件标识，使用 `agentapi get-conversation-metadata <origin_conversation_id>` 预检，超时 10 秒。预检通过后，只向事件的 `origin_conversation_id` 发送，超时 20 秒。`AJIA_HARNESS_SIDECAR_SEND_MODE` 默认 `agent`，使用 `--title=Ajia Harness · <状态>`，状态由事件类型白名单决定。显式设为 `as-user` 时使用 `--as-user`，可通过 `AJIA_HARNESS_SIDECAR_MODEL` 传 `--model`。两个命令均以独立 argv 调用。消息带 `event_id`、`attempt_id`、`task_id` 和受控状态词，指示 A 调用 `accept_cli_task_notice` 后查询任务状态。
- **`send-message` 的 `exit 0` 仅代表入队。Sidecar 保留租约并等待 A 显式收讫，严禁凭退出码调用 `ack`。** 租约过期后 Sidecar 或 A 的 PreInvocation Hook 可重领同一 `event_id`。重领使用新的 `attempt_id`，daemon 核销已落盘的可信收件并跳过发送。
- 预检或发送非零退出、超时或命令不可用时，Sidecar 通过 `nack` 释放租约。daemon 为 Sidecar 通道记录 2–60 秒的指数退避，A 的 Hook 可立即接管。目标不可达时只保留原定向事件，后续仍以原收件会话预检。stderr 仅输出脱敏的结构化状态、事件标识和退避时间。

### 5.2 补投通道：A 的 PreInvocation Hook

Hook 于模型调用前读取 stdin 的宿主 `conversationId`，先通过 `display-notices` 领取该会话 Sidecar 租约内的新展示，再通过 `claim` 补投无有效租约的事件。B 的 Hook 即使知道任务 ID 也取不到 A 的通知。Hook 采用短超时与有界批次，daemon 不可用时让当前模型调用继续。Sidecar 关闭时，A 在下一次模型调用补投。A 一直空闲时条目留在 Outbox，Hook 自身不会发起模型调用。 [PreInvocation 与注入格式](https://antigravity.google/docs/hooks/#preinvocation)

```json
{
  "injectSteps": [
    {
      "systemMessage": {
        "systemMessage": "",
        "metadata": {
          "user_markdown": "> [!TIP]\n> **任务已完成** · `已完成`  \n> 本轮执行已结束。  \n> Ajia Harness · `task_123` · R1 · `09:07`"
        }
      }
    }
  ]
}
```

上例用于 Sidecar 已发模型通知时的纯展示，空 `systemMessage` 不会向模型重复注入。Hook 补投仍使用固定模板发送 `event_id`、`attempt_id` 与显式收讫指令，仅在 `should_display_markdown` 为真时附加同样的展示。daemon 在返回展示前持久化 `user_markdown_displayed`，跨调用和重领去重。若宿主在展示前中止，模型通知仍可重投，已领取的展示不会重发。

**打印 `injectSteps` 前后均不得凭 stdout 写入或 Hook 退出码直接核销。** Hook 补投时先持久化租约与 `attempt_id`，并关联 `invocationNum`。A 调用 `accept_cli_task_notice` 时，`PreToolUse` 注入与来源、事件和尝试绑定的凭据。daemon 校验后登记收件及续推意图，对当前租约可在同一提交内核销。宿主中止、确认调用没发生、或回执无法匹配时，租约到期并按同一 `event_id` 重投。 [PostInvocation 输入和时机](https://antigravity.google/docs/hooks/#postinvocation)

### 5.3 兜底通道：wait_cli_task

不具备可信绑定或通知能力的宿主继续主动调用 `wait_cli_task`，保留 `task_id`、`timeout_sec`、`statuses` 和 `after_seq`。首次默认等待 25 秒，续等默认 150 秒。超时后用 `last_event_seq` 续等，按目标状态处理待审批、完成、失败及取消；待审批后可等后续目标状态。已绑定的任务也可用它取回状态，但查询结果不充当通知回执。 [默认等待时间](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L46) · [等待参数与返回路径](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/ajia_harness/server.py#L976)

## 6. 真实宿主探针

两项均须在目标 Antigravity 版本、实际插件安装形态和真实 A/B 会话中执行。记录宿主版本、命令与退出码、脱敏输入结构、目标轨迹与预期差异。双会话缺陷、探针 B 的包装参数与注入格式，以及探针 A 第一/二阶段的退出语义与跨会话定向唤醒均已完成真实宿主验证。

| 探针 | 步骤与通过条件 | 未通过时的处理 |
| --- | --- | --- |
| A. Sidecar 定向唤醒 | 显式启用临时探针 Sidecar。取 A 的真实 `conversationId`，让 A 空闲且关闭面板，B 保持前台。分别执行 `agentapi send-message --as-user <A> <唯一标记>` 和 `agentapi send-message <A> <另一唯一标记>`。逐次验证 A 是否新增消息、是否启动模型及收到的角色，检查 B 消息、模型调用与前台焦点有无变化，记录退出码与 A 收到的先后。覆盖重启、A 忙碌和暂不可达。至少一种模式须可稳定唤醒指定 A 且完全不扰 B。 | 无合格模式时保持 Sidecar 关闭，由 Hook 补投。灰度只使用通过验证的模式，所有模式均使用显式收讫。 |
| B. PreToolUse 的 MCP 实参 | 临时 Hook 在真实 A 和 B 中截取 `ajia-harness` 派单的 stdin，验证顶层 `conversationId` 和 `toolCall.name`、`toolCall.args` 的实值结构，包括是否为 `call_mcp_tool`、`ServerName`、`ToolName`、`Arguments` 大小写与类型，以及直连模式的命名。脱敏记录字段名、类型及两会话是否区分，再用带 `prompt`、`repo_root` 和施工契约的样本验证浅覆盖保全原字段且绑定可透传，只为 `start_cli_task` 注入派单凭据。同一探针环境验证 Pre/PostInvocation 的关联、注入中止、收讫证据及可选展示字段。 | 未识别的形态保持无绑定并走 `wait_cli_task`，避免用猜测的形态发布 Hook。没有可靠注入回执时采用显式收讫与租约重投。 |

### 探针 A 实测记录

- **第一阶段（退出语义与权限）**：
  - `agentapi get-conversation-metadata <existing_id>` 返回 `exit 0` 和完整会话元数据。查询不存在的 ID 返回 `exit 1`，错误为 `rpc error: code = NotFound desc = not_found: trajectory not found`。
  - `agentapi send-message <nonexistent_id> <msg>` 返回 **`exit 0`**。这个结果只表示入队，目标存在与实际收件须独立验证。Sidecar **严禁凭 `exit 0` 调用 `ack`**，必须保留租约等待 A 调用 `accept_cli_task_notice` 完成可信收讫与核销。
  - 非 Sidecar 进程执行 `agentapi send-message --as-user` 返回 `exit 1`，错误为 `--as-user can only be used by a sidecar, such as a scheduled automation`。宿主将该标志限定在 Sidecar 进程中使用。
- **第二阶段（真机双会话定向唤醒实测通过）**：
  - 在 `~/.gemini/config/config.json` 显式启用 `ajia-harness/conversation-delivery` 后，真实双会话跑通完整闭环（`task_539fd99d25` 合入唤醒 + `task_0164907912` 终极双会话验收）：
  - 会话 A 不调用 `wait_cli_task` 派单（`conversation_delivery_bound=true`）后关闭侧边栏并空闲；用户切到并停留在前台会话 B，在 B 控制塔批准合入 `task_0164907912`；
  - Sidecar 通过 `agentapi send-message --as-user` 先后两次（`v1:task_0164907912:12` `waiting_for_approval` 与 `v1:task_0164907912:13` `approval_granted`）精准唤醒后台空闲的 A，A 均在 1 秒内通过 `accept_cli_task_notice` 完成显式收讫核销；`approval_granted` 与 `completed` 未双发；前台 B 零续推消息、零模型唤醒、零焦点干扰。
  - 另实测发现：Antigravity 在 `PreToolUse` 签发凭据之后才会执行工具调用与人工确认，因此已将 `NOTICE_TICKET_TTL_SEC` 与 `BINDING_TTL_SEC` 放宽至 300 秒、`OUTBOX_LEASE_SEC` 放宽至 120 秒，避免交互确认期间误过期。
- **静默唤醒**。真实 Antigravity 宿主中，`agentapi send-message --title=…` 以 `SYSTEM_MESSAGE` 在 1 秒内唤醒空闲会话，无用户消息气泡。

### 探针 B 实测记录

- **PreToolUse 输入**。真实 A、B 会话的 stdin 顶层均携带 `conversationId` 和 `rootConversationId`，两会话清晰区分。拦截 ajia-harness MCP 派单时，`toolCall.name` 实值为 `call_mcp_tool`。`toolCall.args` 使用 PascalCase，形状为 `{"ServerName":"ajia-harness_ajia-harness","ToolName":"start_cli_task","Arguments":{…}}`。派单使用顶层 `conversationId` 判定收件会话。
- **PreToolUse 浅覆盖**。复制完整的原 `Arguments` 再合并新增字段，原参数完整保留，新增字段真实透传到 MCP Server。宿主在工具结果前附带参数改写提示。
- **PreInvocation 注入**。`systemMessage.metadata.user_markdown`（snake_case）在模型思考前以 0ms 展示延迟渲染，并持续位于可折叠的 `Worked for Xs >` 轨迹之外。宿主支持 GFM 的 `NOTE`（蓝）、`WARNING`（琥珀）、`TIP`（绿）、`CAUTION`（红）、普通引用（灰）与行末双空格换行。`userMarkdown` 和自定义元数据键会被忽略。原先 `accept_cli_task_notice` 的 MCP App iframe 延后出现且会随轨迹折叠，因此展示已移到 Hook。展示仍取自落盘的 `notice_card`，旧条目按原事件补齐。
- **实测范围**。本次记录未附宿主版本号。直连工具形态、PostInvocation 收讫证据及中止语义仍待验证。

## 7. 分阶段实施、兼容回滚与验收

### 实施阶段与改动文件

| 阶段 | 状态与改动交付 |
| --- | --- |
| 0. 探针 | **已完成**。探针 B 确认派单与注入协议；探针 A 第一/二阶段均已在真实双会话中通过 `agentapi send-message --as-user` 定向唤醒验收。 |
| 1. 原子落盘与身份绑定 | **已合入**。修改 `ajia_harness/task_engine.py`、`ajia_harness/daemon.py`、`ajia_harness/server.py`、`ajia_harness/cli_orchestrator.py`，引入绑定、Outbox、认领/确认、收件去重、排他状态文件锁与旧状态兼容，新增 `tests/test_outbox_delivery.py`。 |
| 2. 面板解耦与 Hook 补投 | **已合入并通过双会话实测**。解耦 `mcp_app/src/` 面板直发与旧后台等待、启用协议 v2、退役 `watch-notice` 写入路径并重建 `web/mcp_app.html`；更新原 DOM 入口 `web/tests/goals_inline.cjs`（114 项全过）；新增根级 `hooks.json` 与 `scripts/conversation-delivery-hook.py`；同步 `rules/AGENTS.md` 与 `skills/ajia-harness/SKILL.md`；并将 `BINDING_TTL_SEC` / `NOTICE_TICKET_TTL_SEC` 调至 300 秒、`OUTBOX_LEASE_SEC` 调至 120 秒。 |
| 3. Sidecar 灰度 | **已合入并通过真机主验收**。新增 `sidecars/conversation-delivery/sidecar.json`、标准库消费者 `deliver.py` 和 `tests/test_sidecar_delivery.py`（62 项通过）。在 `~/.gemini/config/config.json` 显式启用后，已完成“A 派单关面板 → B 批准不串 B → Sidecar 隔空唤醒 A 显式收讫”真机闭环。 [插件 Sidecar 配置](https://antigravity.google/docs/sidecars/#configuration) |

兼容旧任务和旧调用时，旧快照中的缺失字段按空值读取，保留原查询结果及工具参数。旧 `watch`、`watch_id` 和界面通知提示参数可在迁移期接受，返回明确的轮询退路。若需保留静默合入选项，改由 A 在派单时设置任务级通知策略，审批所在面板无法改写。先发布面板与服务端的新版审批协议，刷新已挂载的旧侧栏与生成产物，并退役 `watch-notice` 写入路径。切换后服务端拒绝旧 MCP App 的审批和回退请求，避免旧 JavaScript 收到成功响应后直发。全页审批入口与只读查询仍可使用。 [旧版交接指引](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/rules/AGENTS.md#L23) · [插件技能中的旧交接指引](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/skills/ajia-harness/SKILL.md#L27) · [MCP App 构建产物路径](https://github.com/TsaiWinky/ajia-harness/blob/8fbb7316c09aa54b32cceca9488250a13f63d2f2/mcp_app/build.mjs#L11)

回滚优先关闭 Sidecar，保留 Hook 补投。若 Hook 也需关闭，则保留待投递记录与已收讫去重键，并切换为 `wait_cli_task`。禁止回滚到带有面板直发的版本。若必须回退存储实现，先停止全部写入并备份状态，再使用能原样保留新字段的兼容版。旧 daemon 会重写状态文件并丢弃未知字段，不能直接让它写入新版状态。恢复时用原 `event_id` 继续投递。

### 验收测试矩阵

真实宿主用例同时检查 A/B 的消息轨迹、模型唤醒、Outbox 状态与实际后续操作次数。单元测试使用可控时钟、临时状态文件、进程内 handler 和假宿主，避免监听 TCP。真实宿主用例在具备相应能力的环境中另行执行。

| 场景 | 执行方式 | 预期结果 |
| --- | --- | --- |
| **主验收：跨会话审批，投递中途重启** | **真实宿主**。A 不调用 wait 派单后关侧栏，切到 B 批准。分别在认领落盘后发送前、A 已收但 daemon 尚未确认时终止投递进程，重启 Sidecar 或 daemon。 | B 看到审批成功，续推消息与由通知触发的调用均为零。A 最终收到事件，确认成功落盘，同一 `event_id` 的后续操作恰好一次。重放确认无副作用。 |
| Sidecar 关闭，Hook 补投 | **真实宿主**。B 审批后先触发 B 的模型调用，再触发 A。分别让 A 的 Hook 在写 stdout 前退出、让宿主在注入后取消、以及让确认请求丢失。 | B 无注入。A 下次调用补投。缺少收讫证据时事件可重新认领，收到有效确认后终止重投，同一事件的操作只发生一次。 |
| B 查询不误消 | **进程内及真实宿主**。B 对 A 的任务运行 `get_cli_task`、`wait_cli_task`，覆盖 `after_seq`、旧 `watch_id`、传入伪造会话和 A 自己做普通查询。 | 查询返回状态或超时，Outbox 的状态、租约、确认记录均不变，A 之后可正常收取。 |
| 无通知宿主和 Mode A | **进程内及真实宿主**。无 Hook 派单，按首次等待、超时续等、审批后等终态的顺序执行。 | 任务可正常派发和完成；`wait_cli_task` 返回状态、游标与有效审批入口；无跨会话推送，也不要求面板交接。 |
| 面板冷启动与关停 | **真实宿主**。未挂载时调用 `open_harness_ui`，手动以 `{}` 打开侧栏，使用全页控制塔，再关闭侧栏。 | 工具先返回，宿主正常挂载；开关面板不发送消息、不阻塞派单，也不改变收件人或租约。 |
| 事件生产与审批重试 | **进程内**。覆盖待审、批准、重复批准、返工、拒绝、放行、回退、普通完成、自动合入、失败、取消及过期。模拟合入失败。 | 每个规范跃迁产生一条 Outbox，合入的 `approval_granted` 与 `completed` 不双发。审批重试沿用原 ID，合入失败无成功事件，返工后新跃迁有不同 ID。 |
| 持久化故障与版本兼容 | **进程内**。读取旧快照，模拟写入或替换失败，分别从待认领、已认领、已确认、续推已登记的快照重启。尝试清理未确认任务。 | 任务跃迁与对应 Outbox 同时可见或均不可见。重启保留绑定、租约和去重键，未确认事件仍可查询与投递。旧任务保持无归属。 |
| 共用状态文件及子进程写入失败 | **进程内**。以两个端口和同一状态文件启动假 HTTP 服务，并分别注入 CLI 的 PID 与事件落盘故障。 | 第二个 daemon 在读取状态或轮换凭据前退出。进程组终止并回收直接子进程后才解除登记，重启后可恢复原工作区。 |
| 并发认领与迟到确认 | **进程内**。并发启动两个 Sidecar 与 A 的 Hook，续租中断后让租约过期，再提交旧令牌的确认。 | 同时最多一个有效认领，旧令牌无法核销新租约。重复的收件登记与操作请求映射到同一意图。 |
| 不可达收件人及身份伪造 | **进程内及真实宿主**。模拟 `agentapi` 非零退出、超时及 `exit 0` 仅排队，使用 B 的凭据确认 A 的事件，并篡改派单归属和参数。 | 失败后退避并保留事件，A 恢复后仍可领取。B 无法认领或确认，伪造绑定失败。 |
| 停用与恢复 | **进程内及真实宿主**。保留未确认事件关停两条推送通道，查询任务后按 Hook、Sidecar 顺序恢复。 | 期间 `wait_cli_task` 可用。恢复后按原事件 ID 补投，已确认事件无重复执行，旧直发路径未重新启用。 |
