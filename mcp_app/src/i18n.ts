import type { AiReview } from "./types";

export type Locale = "zh" | "en";

const STORAGE_KEY = "ajia-harness-locale";

const messages = {
  // Shared
  brandBrief: ["Ajia Harness 任务简报", "Ajia Harness Task Brief"],
  brandDashboard: ["Ajia Harness 控制塔", "Ajia Harness Control Tower"],
  brandDashboardPending: ["({count} 待审批) Ajia Harness 控制塔", "({count} need review) Ajia Harness Control Tower"],
  brandDashboardOnePending: ["(1 待审批) Ajia Harness 控制塔", "(1 needs review) Ajia Harness Control Tower"],
  switchLanguage: ["Switch to English", "切换为中文"],
  refresh: ["刷新", "Refresh"],
  dismissNotice: ["关闭提示", "Dismiss notice"],
  copied: ["已复制", "Copied"],
  copyFailed: ["复制失败", "Copy failed"],
  all: ["全部", "All"],
  retry: ["重试", "Retry"],
  retryHint: ["创建新任务，从头执行相同指令", "Start a new task with the same instructions"],
  resumeHint: ["在保留的工作树或会话中继续", "Continue in the saved worktree or session"],
  invalidResponse: ["服务返回了无效数据，请刷新后重试。", "Invalid server response. Refresh and try again."],
  retryTask: ["重新执行", "Retry"],
  resumeTask: ["继续执行", "Resume"],
  cancelTask: ["停止并取消", "Stop & Cancel"],
  confirmStop: ["确认停止", "Confirm Stop"],
  stoppingTask: ["正在停止…", "Stopping…"],
  cancelTaskWarning: ["再次点击「确认停止」将中止当前任务。", "Click Confirm Stop to stop this task."],
  cancelTaskDone: ["任务已停止并取消。", "Task stopped and cancelled."],
  cancelTaskFailed: ["无法停止任务：{error}", "Could not stop the task: {error}"],
  unknown: ["未知", "Unknown"],
  unknownError: ["未知错误", "Unknown error"],
  countdown: ["剩余 {time}", "{time} left"],
  files: ["{count} 文件", "{count} files"],
  oneFile: ["1 文件", "1 file"],

  // Startup and status
  loadingBrief: ["正在加载任务 {taskId} 简报…", "Loading task brief for {taskId}…"],
  loadingDashboard: ["正在加载控制塔…", "Loading Control Tower…"],
  refreshingBrief: ["正在刷新任务简报…", "Refreshing task brief…"],
  loadingAppDashboard: ["正在加载 Ajia Harness 控制塔…", "Loading Ajia Harness Control Tower…"],
  connecting: ["正在连接 Ajia Harness…", "Connecting to Ajia Harness…"],
  waitingTask: ["正在等待任务 {taskId} 状态更新…", "Waiting for a status update from task {taskId}…"],
  waiting: ["正在等待任务状态更新…", "Waiting for a task status update…"],
  cancelledTaskCall: ["任务 {taskId} 的工具调用已取消。", "The tool call for task {taskId} was cancelled."],
  cancelledCall: ["工具调用已取消。", "The tool call was cancelled."],
  noTaskStatus: ["未收到任务状态。", "No task status was received."],
  hostConnectionFailed: ["连接宿主失败：{error}", "Could not connect to the host: {error}"],
  daemonConnectionFailed: ["无法连接到本地守护进程：{error}", "Could not connect to the local daemon: {error}"],
  pruneFailed: ["清理失败", "Prune failed"],
  queued: ["排队中", "Queued"],
  running: ["执行中", "Running"],
  needsReview: ["待审批", "Needs Review"],
  completed: ["已完成", "Completed"],
  failed: ["失败", "Failed"],
  cancelled: ["已取消", "Cancelled"],
  progressLabel: ["任务进度", "Task progress"],
  noGoal: ["未记录任务指令。", "No task instructions were recorded."],

  // Observability
  verdictApprove: ["建议批准", "Recommend approval"],
  verdictRework: ["建议返工", "Recommend rework"],
  verdictEscalate: ["建议转人工", "Recommend escalation"],
  verdictReject: ["建议拒绝", "Recommend rejection"],
  riskLow: ["低风险", "Low risk"],
  riskMedium: ["中风险", "Medium risk"],
  riskHigh: ["高风险", "High risk"],
  testAuditPassed: ["测试真实性审查通过", "Test audit passed"],
  testAuditFailed: ["测试真实性审查未通过", "Test audit failed"],
  testAuditUnconfirmed: ["未确认测试真实性审查通过", "Test audit unconfirmed"],
  prechecks: ["增量静态预检", "Static Prechecks"],
  commitPreflight: ["提交预检", "Commit Preflight"],
  hostVerification: ["宿主机验证", "Host Verification"],
  staleHostVerification: ["宿主机验证快照已过期", "Host verification snapshot is stale"],
  missingHostVerification: ["缺少宿主机独立验证证据", "Independent host verification evidence is missing"],
  hostVerificationFailed: ["宿主机验证未通过", "Host verification failed"],
  aiReview: ["AI 审查", "AI Review"],
  reviewGateAi: ["AI 审查", "AI Review"],
  reviewGatesMissing: ["被前置策略拦截，尚未完成：{gates}", "Policy blocked this change. Required checks are pending: {gates}"],
  reviewGatesFallback: ["验证与审查", "verification and review"],
  mergeError: ["合并失败：{error}", "Merge failed: {error}"],
  escalationReason: ["转人工原因：", "Escalation reason: "],
  manualReason: ["待审批原因：", "Approval reason: "],
  manualReview: ["等待人工审阅变更并决定是否合并", "Waiting for a person to review the changes and decide whether to merge"],
  checkpointReview: ["已回退至第 {round} 轮检查点，等待人工审阅并决定是否合并", "Restored checkpoint R{round} for manual review and a merge decision"],
  humanMerge: ["后台审查已通过，等待人工确认合并", "Background review passed. Waiting for manual approval to merge"],
  manualReviewOnly: ["未启用自动审查，需人工审阅变更并决定是否合并", "Automatic review is disabled. Review the changes and decide whether to merge"],
  creatingWorktree: ["创建隔离工作树", "Creating worktree"],
  coding: ["Coder 编码中", "Coding"],
  prechecking: ["增量静态预检中", "Running static prechecks"],
  commitPrechecking: ["提交预检中", "Running commit preflight"],
  verifying: ["宿主机验证中", "Running host verification"],
  reviewing: ["Reviewer 审查中", "Reviewing"],
  researching: ["只读调研中", "Researching"],
  phaseClock: ["当前阶段已耗时", "Elapsed time in this phase"],
  usageLedger: ["Token、缓存与耗时统计", "Token, cache and timing usage"],
  roundTime: ["本轮共 {time}", "Round total: {time}"],
  listSeparator: ["、", ", "],

  // Dashboard
  today: ["今天", "Today"],
  yesterday: ["昨天", "Yesterday"],
  earlier: ["更早", "Earlier"],
  historyRejected: ["已拒绝合并", "Merge rejected"],
  historyCancelled: ["已手动取消", "Cancelled by user"],
  runningFilter: ["进行中", "Running"],
  openBrief: ["打开任务简报", "Open task brief"],
  openTask: ["查看任务详情", "View task details"],
  taskDestination: ["{destination}：{title}", "{destination}: {title}"],
  retriedTask: ["已重新触发任务 {taskId}", "Retried task {taskId}"],
  resumedTask: ["已恢复任务 {taskId}", "Resumed task {taskId}"],
  daemonConflict: ["服务冲突", "Service conflict"],
  daemonOnline: ["服务在线", "Online"],
  daemonOffline: ["服务离线", "Offline"],
  dispatchCheck: ["派单前检查", "Dispatch check"],
  prune: ["清理历史", "Prune"],
  confirmPrune: ["确认清理", "Confirm prune"],
  pruneWarning: ["将清理所有可清理的历史任务及其关联工作树（包括当前筛选之外的任务）。此操作无法撤销。", "Remove all eligible finished tasks and their worktrees, including tasks outside this filter. This cannot be undone."],
  keepHistory: ["保留历史", "Keep history"],
  cleanupPending: ["工作树清理待重试", "Worktree cleanup pending"],
  pruneIncomplete: ["部分工作树尚未清理，对应记录已保留。请稍后重试清理历史。", "Some worktrees remain. Their records were kept. Try pruning again later."],
  signInRequired: ["请在新标签页登录，然后返回这里重试。", "Open the sign-in page in a new tab, then return here and retry."],
  signIn: ["登录", "Sign in"],
  emptyHeading: ["等待第一项任务", "Ready for your first task"],
  exampleHeading: ["只读审查示例", "Read-only review example"],
  copyExample: ["复制指令", "Copy prompt"],
  examplePrompt: ["请用 Ajia Harness 派发 reviewer，审查当前工作区的改动，列出风险和缺少的测试。", "Use Ajia Harness to have a reviewer inspect my workspace changes and list risks and missing tests."],
  exampleCopied: ["已复制示例，可粘贴到对话中。", "Prompt copied. Paste it into your chat."],
  exampleCopyFallback: ["无法访问剪贴板，请手动复制示例。", "Clipboard unavailable. Select and copy the example manually."],
  reviewBrief: ["查看简报", "Review"],
  modelTimeout: ["执行超时", "Execution timed out"],
  modelTimeoutAfter: ["执行超时（{seconds} 秒）", "Execution timed out ({seconds}s)"],
  pruneError: ["清理失败：{error}", "Prune failed: {error}"],
  prunedTasks: ["已清理 {count} 个历史任务及工作树。", "Pruned {count} finished tasks and their worktrees."],
  prunedOneTask: ["已清理 1 个历史任务及工作树。", "Pruned 1 finished task and its worktree."],
  liveSync: ["实时同步", "Live Sync"],
  liveSyncOn: ["自动刷新已开启", "Automatic refresh is on"],
  liveSyncOff: ["自动刷新已关闭", "Automatic refresh is off"],
  daemonConflictTitle: ["Mode B 守护进程版本或目录冲突", "Mode B daemon version or directory conflict"],
  daemonRefresh: ["请重启守护进程，然后点击刷新。", "Restart the daemon, then click Refresh."],
  daemonNotRunning: ["Mode B 守护进程未运行", "Mode B daemon is offline"],
  daemonUnreachable: ["无法连接到 {url}。请先启动守护进程后点击刷新：", "Could not connect to {url}. Start the daemon, then click Refresh:"],
  statusFilters: ["按任务状态筛选", "Filter by task status"],
  searchPlaceholder: ["搜索任务标题、ID 或摘要…", "Search task titles, IDs, or summaries…"],
  searchLabel: ["搜索任务标题、ID 或摘要", "Search task titles, IDs, or summaries"],
  noMatchingTasks: ["当前筛选条件下没有任务。", "No tasks match these filters."],
  noTasks: ["当前没有 CLI 任务。可在对话中派发 coder / reviewer 任务。", "No CLI tasks yet. Start a coder or reviewer task in chat."],
  clearFilters: ["清空筛选", "Clear filters"],
  awaitingYourReview: ["待审批", "Needs Review"],
  history: ["历史记录", "History"],
  collapse: ["折叠", "Collapse"],
  expand: ["展开", "Expand"],

  // Diff
  diffStat: ["变更统计", "Diff Stat"],
  diffStatEstimate: ["共 {count} 行变动，增删数为估算", "{count} changed lines. Additions and deletions are estimates."],
  diffSelectFile: ["选择 Diff 文件", "Select diff file"],
  diffAllFiles: ["全部文件（{count}）", "All files ({count})"],
  diffRefresh: ["刷新 Diff", "Refresh Diff"],
  diffChooseMode: ["切换代码视图", "Change diff view"],
  diffUnified: ["单栏", "Unified"],
  diffSplit: ["双栏", "Split"],
  diffCopy: ["复制 Diff", "Copy Diff"],
  clipboardBlocked: ["复制受限", "Clipboard blocked"],
  diffLoading: ["正在加载代码变更…", "Loading code changes…"],
  diffError: ["加载 Diff 失败：{error}", "Could not load diff: {error}"],
  diffMissingSnapshot: ["未能读取 R{round} 的 Diff 快照。", "The R{round} diff snapshot is unavailable."],
  diffMissingCurrent: ["未能读取当前 Diff 快照。", "The current diff snapshot is unavailable."],
  diffTruncated: ["Diff 超过单次预览上限，已截断显示。", "The diff exceeds the preview limit and has been truncated."],
  diffArchiveTruncated: ["归档中的此文件 Diff 可能不完整，已显示可用内容。", "This archived diff may be incomplete. Showing the available changes."],
  diffSwitchFiles: ["可在上方切换文件，逐个查看改动。", " Select a file above to view its changes."],
  diffArchiveMissingFile: ["归档中未保留此文件的 Diff。", "The archive contains no diff for this file."],
  diffEmpty: ["当前任务或所选文件暂无代码 Diff。", "No code diff is available for this task or file."],
  openSource: ["打开源码", "Open Source"],
  openCurrentSource: ["打开当前源码", "Open Current"],
  diffOpenSourceTitle: ["在 IDE 侧边栏打开源码", "Open source in the IDE side pane"],
  diffOpenCurrentTitle: ["在 IDE 侧边栏打开当前源码", "Open current source in the IDE side pane"],
  diffAttach: ["附带到对话", "Attach to Chat"],
  diffAttachTitle: ["将该文件 Diff 附带为下一条对话消息的上下文", "Attach this file’s diff as context for your next chat message"],
  diffAttached: ["已将 {path} 的 Diff 附带到下一条消息。", "Attached the diff for {path} to your next message."],
  diffBinary: ["二进制文件改动，不展示文本 Diff。", "Binary file changed. No text diff is available."],
  diffNoHunks: ["无文本变更块（可能为空文件改动或内容已被截断）。", "No text hunks. The change may affect an empty file or have been truncated."],

  // Brief
  controlTower: ["控制塔", "Control Tower"],
  backToDashboard: ["返回控制塔", "Control Tower"],
  taskHeading: ["任务 {taskId}", "Task {taskId}"],
  brief: ["任务简报", "Task Brief"],
  briefDaemonRestart: ["请重启守护进程，然后重新打开任务简报。", "Restart the daemon, then reopen the task brief."],
  briefDaemonUnreachable: ["无法连接 Mode B 守护进程（{url}）。请确认守护进程已启动。", "Could not connect to the Mode B daemon ({url}). Check that it is running."],
  briefError: ["加载任务简报失败：{error}", "Could not load task brief: {error}"],
  taskMissing: ["任务不存在", "Task not found"],
  openFileOk: ["已在侧边栏打开：{path}", "Opened in the side pane: {path}"],
  openFileCopied: ["当前视图无侧边栏，已复制路径：{path}", "Copied the path to the clipboard: {path}"],
  openFileFailed: ["无法在当前视图打开：{path}", "Could not open in this view: {path}"],
  copyTaskIdTitle: ["点击复制任务 ID", "Copy task ID"],
  copyTaskId: ["复制任务 ID：{taskId}", "Copy task ID: {taskId}"],
  copyTaskIdUnavailable: ["当前环境不支持剪贴板，请手动复制任务 ID。", "Clipboard access is unavailable. Copy the task ID manually."],
  taskIdCopied: ["已复制任务 ID：{taskId}", "Copied task ID: {taskId}"],
  copyTaskIdFailed: ["复制失败，请手动复制任务 ID。", "Copy failed. Copy the task ID manually."],
  reworkNumber: ["返工 #{count}", "Rework #{count}"],
  expandFullBrief: ["展开完整简报", "Expand full brief"],
  expandBrief: ["展开简报", "Expand brief"],
  elapsed: ["耗时 {time}", "Elapsed {time}"],
  attachedContext: ["已附带到下一条消息：{label}", "Attached to your next message: {label}"],
  clearContext: ["清除上下文", "Clear context"],
  taskGoal: ["任务目标", "Task Goal"],
  collapseGoal: ["收起目标", "Collapse goal"],
  expandGoal: ["展开完整目标", "Expand full goal"],
  taskDetails: ["任务详情", "Task details"],
  overviewTab: ["概览", "Overview"],
  diffTab: ["代码变更", "Code Changes"],
  activityTab: ["活动轨迹", "Activity"],
  overview: ["执行概览", "Execution Overview"],
  rounds: ["执行轮次", "Execution rounds"],
  currentRound: ["· 当前", "· Current"],
  currentRoundAria: ["R{round}，当前轮次", "R{round}, current round"],
  historicalRound: ["正在查看 R{round} 的历史快照。审批仅适用于当前轮次。", "Viewing the R{round} snapshot. Only the current round can be approved."],
  returnToCurrent: ["返回 R{round} 审批", "Review R{round}"],
  staleBrief: ["状态同步失败，当前显示上次加载的结果。{error}", "Could not refresh. Showing the last known state. {error}"],
  followRound: ["跟随当前轮次", "Follow current round"],
  roundCodeChanges: ["R{round} · 代码变更", "R{round} · Code Changes"],
  executionRunning: ["正在执行中…", "Running…"],
  noSummary: ["暂无输出总结。", "No summary yet."],
  showDiffCount: ["展开代码 Diff（{count} 文件）", "Show Code Diff ({count} files)"],
  showDiff: ["展开代码 Diff", "Show Code Diff"],
  changedFiles: ["变更文件 · {count}", "Changed Files · {count}"],
  viewFileDiff: ["查看 {path} 的 Diff", "View diff for {path}"],
  openFileTitle: ["在侧边栏打开源码：{path}", "Open source in the side pane: {path}"],

  // Activity
  activityRead: ["读取", "Read"],
  activityEdit: ["编辑", "Edit"],
  activityCommand: ["命令", "Command"],
  activitySearch: ["搜索", "Search"],
  activityMessage: ["消息", "Message"],
  activityReview: ["审查", "Review"],
  activityTool: ["工具", "Tool"],
  activitySystem: ["系统", "System"],
  liveActivity: ["实时活动流", "Live Activity"],
  awaitingActivity: ["等待活动上报", "Waiting for activity"],
  recentActivity: ["最近活动，最新在前", "Recent activity, newest first"],
  activity: ["活动", "Activity"],
  repeatEdit: ["同一秒内重复编辑 {count} 次", "Edited {count} times in the same second"],
  pairedCommand: ["{command}", "Finished {command}"],
  workspaceContract: ["工作区契约", "Workspace Contract"],
  reworkHistory: ["历史返工指引（{count} 次）", "Rework History ({count})"],
  taskEvents: ["任务事件流（显示 {shown} / 总计 {total}）", "Task Events ({shown} of {total} shown)"],
  hideRawEvents: ["隐藏原始流事件", "Hide raw events"],
  showRawEvents: ["显示原始流事件", "Show raw events"],
  noEvents: ["暂无事件记录。", "No events yet."],

  // Pipeline and checks
  executionStages: ["执行阶段", "Execution stages"],
  stageCompletion: ["{label} · {detail}（完成于 {time}）", "{label} · {detail} (finished at {time})"],
  dispatch: ["派单", "Dispatch"],
  dispatched: ["已派单", "Dispatched"],
  executeTask: ["任务执行", "Execution"],
  ended: ["已结束", "Finished"],
  processExitOk: ["进程正常退出", "Process exited successfully"],
  processExitFailed: ["进程退出失败", "Process exited with an error"],
  zeroDiff: ["未产生文件变更", "No file changes"],
  zeroDiffUnverified: ["未产生文件变更，缺少与当前工作区快照匹配且通过的宿主机独立验证证据", "No file changes. Passing independent host verification for the current worktree snapshot is missing."],
  reviewedSnapshotDrift: ["工作区与已审查快照不一致，请重新验证和审查", "The worktree has changed since review. Verify and review it again."],
  interrupted: ["已中断", "Interrupted"],
  awaitingExecution: ["待执行", "Awaiting execution"],
  checkCounts: ["{passed} 通过 · {failed} 失败", "{passed} passed · {failed} failed"],
  precheckRunning: ["预检中", "Running checks"],
  passedState: ["已通过", "Passed"],
  requiresAttention: ["需人工处理", "Needs attention"],
  didNotPass: ["未通过", "Failed"],
  verification: ["验证", "Verification"],
  verificationRunning: ["验证中", "Verifying"],
  skipped: ["跳过", "Skipped"],
  awaitingVerification: ["待验证", "Awaiting verification"],
  notRun: ["未执行", "Not run"],
  policyGate: ["策略拦截", "Policy Gate"],
  escalated: ["已转人工", "Escalated"],
  research: ["只读调研", "Research"],
  researchRunning: ["调研中", "Researching"],
  reviewRunning: ["审查中", "Reviewing"],
  awaitingResearch: ["待调研", "Awaiting research"],
  awaitingReview: ["待审查", "Awaiting review"],
  researchNotRun: ["未调研", "Research not run"],
  reviewNotRun: ["未审查", "Review not run"],
  finishStep: ["完成", "Complete"],
  manualApproval: ["人工审批", "Approval"],
  reworkStep: ["返工", "Rework"],
  enteredRework: ["已转入返工", "Rework requested"],
  priorApproval: ["曾进入审批", "Entered approval"],
  executionEnded: ["执行结束", "Execution ended"],
  awaitingAction: ["待处理", "Pending"],
  timedOut: ["超时", "Timed out"],
  passed: ["通过", "Passed"],
  exitCode: ["退出码 {code}", "Exit code {code}"],
  matchedFiles: ["命中文件：{files}", "Matched files: {files}"],
  noOutput: ["（无输出）", "(No output)"],
  automatedChecks: ["自动化检查", "Automated Checks"],
  attachCheck: ["附带到对话", "Attach to Chat"],
  attachLabel: ["附带{label}", "Attach {label}"],
  attachedCheck: ["已附带到下一条消息：{label}", "Attached to your next message: {label}"],
  attachError: ["附带失败：{error}", "Could not attach context: {error}"],
  checkContextTitle: ["{label} ({taskId})", "{label} ({taskId})"],
  checkContextStatus: ["- {name}（{status}）", "- {name} ({status})"],
  verifyCheckLabel: ["验证{status}：{command}", "Verification ({status}): {command}"],
  checkNeedsAction: ["需处理", "Needs action"],
  policyEscalation: ["策略已转人工", "Escalated by policy"],
  riskOther: ["风险 {risk}", "Risk: {risk}"],
  reviewerRework: ["Reviewer 返工建议", "Reviewer rework notes"],

  // Checkpoint and approval
  rollbackError: ["回退失败：{error}", "Rollback failed: {error}"],
  rollbackReworkDone: ["已回退至 R{round} 并排队返工。", "Restored R{round} and queued rework."],
  rollbackApprovalDone: ["已恢复 R{round} 快照并生成新审批单。", "Restored the R{round} snapshot and created a new approval request."],
  rollbackCallError: ["回退调用异常：{error}", "Rollback request failed: {error}"],
  checkpointRollback: ["Checkpoint 回退", "Checkpoint Rollback"],
  rollbackRework: ["回退到 R{round} 并返工", "Restore R{round} & Rework"],
  rollbackApprovalConfirm: ["确认恢复 R{round} 并待审批", "Confirm Restore to R{round}"],
  rollbackApproval: ["恢复 R{round} 快照并待审批", "Restore R{round} for Approval"],
  optionalSteering: ["返工指引（选填）", "Rework instructions (optional)"],
  rollbackReworkConfirm: ["确认回退到 R{round} 并返工", "Confirm R{round} Rework"],
  rollbackWarning: ["再次点击将用 R{round} 快照替换当前工作树，并生成新审批单。", "Click again to replace the worktree with the R{round} snapshot and create a new approval request."],
  presetTests: ["请补充或修复单元测试并确保全部通过", "Add or fix unit tests and make sure all tests pass."],
  presetScope: ["请缩小修改范围，仅修改工作区契约允许的路径", "Narrow the changes to the paths allowed by the workspace contract."],
  presetEdgeCases: ["请修复边界条件与错误处理逻辑", "Fix edge cases and error handling."],
  decisionAutoApproved: ["AI 自动批准", "AI auto-approved"],
  decisionHumanMerge: ["审查通过，待人工合并", "Review passed, awaiting merge"],
  decisionAutoRework: ["自动返工", "Automatic rework"],
  decisionEscalated: ["转人工审批", "Escalated for approval"],
  decisionApproved: ["已批准", "Approved"],
  decisionRejected: ["已拒绝", "Rejected"],
  decisionRework: ["已转返工", "Rework requested"],
  decisionContinued: ["已放行审查", "Review continued"],
  decisionExpired: ["已过期", "Expired"],
  merging: ["正在合并…", "Merging…"],
  mergeInProgress: ["正在批准并合并变更到目标分支…", "Approving and merging changes into the target branch…"],
  mergeDone: ["已批准并合并变更到目标分支。", "Approved and merged changes into the target branch."],
  approvingCompletion: ["正在批准完成…", "Approving completion…"],
  approvalCompletionDone: ["已批准完成任务。", "Task completion approved."],
  requestingRework: ["正在打回返工…", "Requesting Rework…"],
  sendingRework: ["正在发送返工…", "Requesting Rework…"],
  reworkInProgress: ["正在提交返工指引…", "Submitting rework instructions…"],
  reworkDone: ["已打回返工，工作树与 CLI 会话已保留。", "Rework requested. The worktree and CLI session are available for the next round."],
  discarding: ["正在丢弃…", "Discarding…"],
  discardInProgress: ["正在拒绝审批并丢弃工作树改动…", "Rejecting approval and discarding worktree changes…"],
  discardDone: ["已拒绝审批并丢弃该任务工作树。", "Rejected approval and discarded the task worktree."],
  continuing: ["正在放行…", "Continuing…"],
  continueInProgress: ["正在放行以继续后台验证与审查…", "Resuming background verification and review…"],
  continueDone: ["已放行，后台将继续验证与审查。", "Background verification and review will continue."],
  approvalRejected: ["已拒绝审批并丢弃该任务工作树改动", "Approval rejected and worktree changes discarded"],
  approvalExpired: ["审批已过期", "Approval expired"],
  taskCancelledByUser: ["任务已手动取消", "Task cancelled by user"],
  syncingStatus: ["正在同步最新状态…", "Syncing the latest status…"],
  approvalRequired: ["需要审批", "Approval Required"],
  reviewGateWarning: ["当前改动{reason}。", "{reason}."],
  skipReviewWarning: ["将跳过剩余验证与审查并直接合并，再次点击确认。", "This will merge the changes and skip the remaining verification and review. Click again to confirm."],
  discardWarning: ["再次点击「确认拒绝并丢弃」将永久丢弃该工作树的改动。", "Click Confirm Discard to permanently discard the worktree changes."],
  steeringRequired: ["请输入具体的返工指引后再提交。", "Enter specific rework instructions before submitting."],
  approvalFailed: ["提交失败：{error}", "Could not submit decision: {error}"],
  approvalCallError: ["调用异常：{error}", "Approval request failed: {error}"],
  mergeFailedTitle: ["合并失败", "Merge failed"],
  reworkMergeFailure: ["带失败原因打回返工", "Rework with Merge Error"],
  reworkMergeInstruction: ["请修复合并失败的原因。\n{error}", "Fix the cause of the merge failure.\n{error}"],
  continueReview: ["放行并继续验证/审查", "Continue Review"],
  confirmSkipReview: ["确认跳过审查直接合并", "Confirm Merge"],
  skipReview: ["跳过审查直接合并", "Merge Without Review"],
  approveMerge: ["批准并合并", "Approve & Merge"],
  approveCompletion: ["批准完成", "Approve Completion"],
  skipReviewComplete: ["跳过审查并批准完成", "Approve Completion Without Review"],
  confirmSkipReviewComplete: ["确认跳过审查并批准完成", "Confirm Completion"],
  skipReviewCompleteWarning: ["将跳过剩余验证与审查并批准完成，再次点击确认。", "This will approve completion and skip the remaining verification and review. Click again to confirm."],
  hideRework: ["收起返工指引", "Hide Rework"],
  requestRework: ["打回返工", "Rework"],
  confirmDiscard: ["确认拒绝并丢弃", "Confirm Discard"],
  discard: ["拒绝并丢弃", "Discard"],
  steering: ["返工指引", "Rework instructions"],
  steeringPlaceholder: ["输入返工指引，将在原工作树继续修改…", "Enter instructions for the CLI worker to continue in the same worktree…"],
  sendRework: ["发送返工指令", "Request Rework"],
  stampVerdict: ["审批结论：{label}", "Approval verdict: {label}"],
  escalationEvidence: ["转人工原因：{reason}", "Escalation reason: {reason}"],
  taskStatus: ["任务状态：{status}", "Task status: {status}"],
  retryQueued: ["已重新排队执行。", "Task queued for retry."],
  resumed: ["已恢复执行。", "Task resumed."],
} as const;

export type MessageKey = keyof typeof messages;

type Placeholders<Text extends string> = Text extends `${string}{${infer Name}}${infer Rest}`
  ? Name | Placeholders<Rest>
  : never;
type MessageArgs<K extends MessageKey> = [Placeholders<(typeof messages)[K][number]>] extends [never]
  ? []
  : [params: Record<Placeholders<(typeof messages)[K][number]>, string | number>];

let locale: Locale = "zh";
let userLocale: Locale | undefined;
let serverLocale: Locale | undefined;

export function parseLocale(value: unknown): Locale | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim().toLowerCase();
  return normalized === "zh" || normalized === "en" ? normalized : undefined;
}

function applyLocale(next: Locale): Locale {
  locale = next;
  if (typeof document !== "undefined") {
    document.documentElement?.setAttribute("lang", next === "en" ? "en" : "zh-CN");
  }
  return locale;
}

export function initLocale(hostLocale?: string): Locale {
  // An explicit choice still wins for this session if storage is blocked.
  if (userLocale) return applyLocale(userLocale);
  if (serverLocale) return applyLocale(serverLocale);

  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved === "zh" || saved === "en") return applyLocale(saved);
  } catch {
    // Storage can be restricted in embedded views or unavailable in a mock DOM.
  }

  if (/^en\b/i.test(hostLocale ?? "")) return applyLocale("en");
  if (/^zh\b/i.test(hostLocale ?? "")) return applyLocale("zh");
  const browserLocale = typeof navigator === "undefined" ? "" : navigator.language ?? "";
  return applyLocale(/^en\b/i.test(browserLocale) ? "en" : "zh");
}

export function syncServerLocale(next: Locale): Locale {
  serverLocale = next;
  userLocale = undefined;
  try {
    localStorage.setItem(STORAGE_KEY, next);
  } catch {
    // Keep the in-memory selection when persistence is unavailable.
  }
  return applyLocale(next);
}

export function getLocale(): Locale {
  return locale;
}

export function setLocale(next: Locale): Locale {
  userLocale = next;
  try {
    localStorage.setItem(STORAGE_KEY, next);
  } catch {
    // Keep the in-memory selection when persistence is unavailable.
  }
  return applyLocale(next);
}

export function toggleLocale(): Locale {
  return setLocale(locale === "zh" ? "en" : "zh");
}

export function t<K extends MessageKey>(key: K, ...[params]: MessageArgs<K>): string {
  const template = messages[key][locale === "en" ? 1 : 0];
  return params ? template.replace(/\{(\w+)\}/g, (_, name: string) =>
    String((params as Record<string, string | number>)[name])) : template;
}

// Resolve feedback at render time so an existing toast follows the switcher.
export function message<K extends MessageKey>(key: K, ...args: MessageArgs<K>): () => string {
  return () => t(key, ...args);
}

const ACTIVITY_PREFIXES = new Map([
  ["执行命令", "Run"],
  ["命令结束", "Finished"],
  ["读取文件", "Read"],
  ["修改文件", "Edit"],
  ["搜索", "Search"],
  ["查看", "Inspect"],
  ["搜索网页", "Search the web"],
  ["调用 MCP 工具", "Call MCP tool"],
  ["分析任务", "Analyze task"],
  ["已提交审查结果", "Review results submitted"],
]);

export function translateActivitySummary(summary: string): string {
  if (locale === "zh") return summary;
  for (const [prefix, label] of ACTIVITY_PREFIXES) {
    if (summary === prefix) return label;
    if (summary.startsWith(`${prefix} `)) {
      const detail = summary.slice(prefix.length + 1);
      const suffix = prefix === "修改文件" ? / 等 (\d+) 个文件$/.exec(detail) : null;
      return suffix ? `${label} ${detail.slice(0, suffix.index)} (${suffix[1]} files)` : `${label} ${detail}`;
    }
  }
  return summary;
}

export function translateTaskError(text: string, context: "brief" | "history" = "brief"): string {
  const trimmed = text.trim();
  switch (trimmed) {
    case "approval_rejected": return t(context === "history" ? "historyRejected" : "approvalRejected");
    case "approval_expired": return t("approvalExpired");
    case "cli_timeout": return t("modelTimeout");
    case "explicit_cancel":
    case "cancelled_by_user": return t(context === "history" ? "historyCancelled" : "taskCancelledByUser");
  }
  const timeoutAfter = /^cli_timeout_after_(\d+)s$/.exec(trimmed);
  if (timeoutAfter) return t("modelTimeoutAfter", { seconds: timeoutAfter[1] });
  for (const key of ["reviewedSnapshotDrift", "staleHostVerification", "missingHostVerification",
    "hostVerificationFailed", "testAuditUnconfirmed", "zeroDiff", "zeroDiffUnverified"] as const) {
    if (text === messages[key][0]) return t(key);
  }
  if (messages.noTaskStatus.some((label) => label === text)) return t("noTaskStatus");
  for (const template of messages.daemonConnectionFailed) {
    const [prefix] = template.split("{error}");
    if (text.startsWith(prefix)) return t("daemonConnectionFailed", { error: text.slice(prefix.length) });
  }
  return text;
}

const VERDICT_LABELS = new Map<string, "verdictApprove" | "verdictRework" | "verdictEscalate" | "verdictReject">([
  ["approve", "verdictApprove"],
  ["rework", "verdictRework"],
  ["escalate", "verdictEscalate"],
  ["reject", "verdictReject"],
]);
const RISK_LABELS = new Map<string, "riskLow" | "riskMedium" | "riskHigh">([
  ["low", "riskLow"], ["medium", "riskMedium"], ["high", "riskHigh"],
]);

export function reviewVerdictLabel(value?: string): string {
  const key = value && VERDICT_LABELS.get(value);
  return key ? t(key) : "";
}

export function reviewRiskLabel(value?: string): string {
  const key = value && RISK_LABELS.get(value);
  return key ? t(key) : "";
}

export function testAuditValue(review?: AiReview | null): boolean | null | undefined {
  return review?.test_audit_passed === undefined ? review?.tests_passed : review.test_audit_passed;
}

export function testAuditLabel(audit?: boolean | null): string {
  return audit === true ? t("testAuditPassed") : audit === false ? t("testAuditFailed")
    : audit === null ? t("testAuditUnconfirmed") : "";
}

export function reviewSummaryLabels(review: AiReview): string {
  return [reviewVerdictLabel(review.verdict), reviewRiskLabel(review.risk_level), testAuditLabel(testAuditValue(review))]
    .filter(Boolean).join(" · ");
}

export function translateReviewSummary(text: string): string {
  return text.replace(
    /\bverdict\s*=\s*["']?(approve|rework|escalate|reject)["']?\s*[,，·]\s*risk_level\s*=\s*["']?(low|medium|high)["']?\s*[,，·]\s*(?:test_audit_passed|tests_passed)\s*=\s*(true|false|null)\b/g,
    (_, verdict: string, risk: string, tests: string) => reviewSummaryLabels({
      verdict,
      risk_level: risk,
      test_audit_passed: tests === "null" ? null : tests === "true",
    }),
  );
}
