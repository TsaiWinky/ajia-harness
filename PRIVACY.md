# Ajia Harness 隐私说明 / Privacy Policy

## 中文

**派单前检查。** 默认只检查本机配置与执行条件。仅在启用登录检查时，Ajia Harness 才会调用相关 CLI 的登录状态命令。程序丢弃这些命令的输出，仅根据退出状态报告结果。

**任务数据。** Ajia Harness 处理任务指令、仓库路径、代码和差异、命令输出、审查意见及审批记录。启用会话通知时，它还会使用会话标识来投递任务更新。MCP 客户端可按工具请求收到任务结果、差异或文件内容。

**本地存储。** 默认情况下，守护进程将任务状态、审批凭据和隔离工作区放在数据目录的 `runtime/` 下，将日志写入 `logs/`。数据目录默认为项目根目录，可通过 `AJIA_HARNESS_DATA_DIR` 更改。请限制这些目录的访问权限，分享日志前先检查敏感内容。

**外部服务。** 守护进程默认监听本机 `127.0.0.1`。宿主应用、Codex、Claude 及审查工具可能根据配置向各自的服务商发送指令、代码和输出。验证命令也可能访问网络。提交敏感任务前，请检查这些工具的权限及服务商的数据保留设置。

**保留与清理。** 任务结束后，本地记录可能继续保留。可在控制台清理符合条件的已结束任务及关联工作区。日志、Git 历史、宿主会话和服务商保存的数据需分别管理。

## English

**Dispatch check.** By default the preview checks local settings and execution requirements. A login check is opt-in. Ajia Harness discards the login commands' output and reports results based on exit status.

**Task data.** Ajia Harness processes instructions, repository paths, code and diffs, command output, reviews and approval decisions. When conversation notifications are enabled, it uses conversation identifiers to route updates. MCP clients can request task results, diffs and file contents.

**Local storage.** By default, the daemon stores task state, approval credentials and isolated worktrees under `runtime/` and writes logs to `logs/`. Both are relative to the data directory, which defaults to the project root. Set `AJIA_HARNESS_DATA_DIR` to change it. Restrict access to these directories and check logs for sensitive content before sharing them.

**External services.** The daemon listens on `127.0.0.1` by default. Depending on their configuration, the host app, Codex, Claude and review tools may send instructions, code and output to their providers. Verification commands may also access the network. Check tool permissions and provider retention settings before running sensitive tasks.

**Retention and cleanup.** Local records can persist after tasks finish. Use the console to prune eligible finished tasks and associated worktrees. Manage logs, Git history, host conversations and provider records separately.
