import type { HostBridge } from "../host";
import * as icons from "../icons";
import {
  cleanPrompt,
  el,
  formatDuration,
  formatFullDateTime,
  formatShortTime,
  formatTime,
  formatTime24,
  GOAL_PREVIEW_LENGTH,
  renderRichSummary,
  renderTaskProgress,
  statusTone,
  summarizePrompt,
  taskStatusLabel,
  type FileClickHandler,
} from "../markdown";
import type { HarnessRpc, RollbackRoundParams } from "../rpc";
import type {
  AiReview,
  ApprovalDecision,
  ApprovalRecord,
  BriefPayload,
  HostVerificationResult,
  LiveActivityItem,
  TaskEvent,
  TaskRecord,
  TaskRound,
} from "../types";
import {
  createLazyDiffState, parseDiffStat, renderDiffStatBody, renderDiffStatSummary, renderDiffStatValues,
  renderLazyDiffPanel, type LazyDiffState,
} from "./diff";
import {
  RISK_LABELS,
  VERDICT_LABELS,
  formatActivitySummary,
  renderPhaseClock,
  renderUsageLedger,
  resolveApprovalReason,
  resolveExplicitEscalationReason,
  reviewGateReason,
  taskPhaseLabel,
  type ApprovalReason,
} from "./observability";

const ACTIVITY_LABELS: Record<LiveActivityItem["kind"], string> = {
  read: "读取",
  edit: "编辑",
  command: "命令",
  search: "搜索",
  message: "消息",
  review: "审查",
  tool: "工具",
};
const ACTIVITY_SOURCES: Record<LiveActivityItem["source"], string> = {
  coder: "Coder",
  reviewer: "Reviewer",
  system: "系统",
};
const TASK_EVENT_TONES = new Map([
  ["completed", "ok"],
  ["approval_granted", "ok"],
  ["auto_approved", "ok"],
  ["precheck_completed", "ok"],
  ["host_verify_completed", "ok"],
  ["commit_preflight_completed", "ok"],
  ["waiting_for_approval", "warn"],
  ["rework_requested", "warn"],
  ["auto_rework", "warn"],
  ["round_rolled_back", "warn"],
  ["failed", "danger"],
  ["cancelled", "danger"],
  ["merge_failed", "danger"],
  ["approval_rejected", "danger"],
  ["started", "info"],
  ["queued", "info"],
]);

const ACTIVITY_ICON_PATHS: Record<LiveActivityItem["kind"], string> = {
  message: "M4 2.5h8A2.5 2.5 0 0 1 14.5 5v4a2.5 2.5 0 0 1-2.5 2.5H6l-3 2.75v-3A2.5 2.5 0 0 1 1.5 9V5A2.5 2.5 0 0 1 4 2.5Z",
  command: "m2.5 4.5 3.5 3.5-3.5 3.5M8 11.5h5.5",
  edit: "M2.5 13.5l.75-3.5L11 2.25a1.5 1.5 0 0 1 2.12 0l.63.63a1.5 1.5 0 0 1 0 2.12L6 12.75l-3.5.75ZM9.75 3.5l2.75 2.75",
  read: "M4 1.75h5l3.5 3.5v8a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V2.75a1 1 0 0 1 1-1ZM9 1.75v3.5h3.5M5.5 8.5h4.5m-4.5 2.5h4.5",
  search: "M11.5 7a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0Zm-1.3 3.2 3.3 3.3",
  review: "M8 1.75 13 4v3.5c0 3.25-2.25 5.5-5 6.75-2.75-1.25-5-3.5-5-6.75V4l5-2.25ZM5.75 8l1.5 1.5 3-3",
  tool: "M8.2 6.7a3.7 3.7 0 0 1 4.5-4.5l-2.1 2.1 1.8 1.8 2.1-2.1a3.7 3.7 0 0 1-4.5 4.5l-5.3 5.3a1.3 1.3 0 0 1-1.8-1.8l5.3-5.3Z",
};

const QUICK_STEERS = [
  "请补充或修复单元测试并确保全部通过",
  "请缩小修改范围，严格遵守施工契约路径边界",
  "请修复边界条件与错误处理逻辑",
];

const DECISION_LABELS: Record<string, string> = {
  auto_approved: "AI 自动批准",
  awaiting_human_merge: "审查通过，待人工合入",
  auto_rework: "自动返工",
  escalated: "升级人工定夺",
  pending: "待定夺",
  approved: "已批准",
  rejected: "已否定",
  rework: "已转返工",
  continued: "已放行审查",
  expired: "已过期",
};

const APPROVAL_STAMP_VERDICTS = new Map([
  ["approved", { label: "已批准", subtitle: "APPROVED", tone: "ok" }],
  ["continued", { label: "已放行", subtitle: "CONTINUED", tone: "ok" }],
  ["rework", { label: "已转返工", subtitle: "REWORK", tone: "warn" }],
  ["rejected", { label: "已否定", subtitle: "REJECTED", tone: "danger" }],
  ["expired", { label: "已过期", subtitle: "EXPIRED", tone: "muted" }],
]);

const APPROVAL_STEPS: Record<ApprovalDecision, { button: string; active: string; outcome: string }> = {
  approve: { button: "正在合并…", active: "正在批准并合并变更到目标分支…", outcome: "已批准并合并变更到目标分支。" },
  rework: { button: "正在打回返工…", active: "正在提交返工指引…", outcome: "已打回返工，工作树与 CLI 会话已保留。" },
  reject: { button: "正在丢弃…", active: "正在否定审批并丢弃工作树变更…", outcome: "已否定并丢弃该任务工作树。" },
  continue_review: { button: "正在放行…", active: "正在放行以继续后台验证与审查…", outcome: "已放行，后台将继续验证与审查。" },
};

const TASK_ERROR_LABELS = new Map([
  ["approval_rejected", "已否定并丢弃该任务工作树变更"],
  ["approval_expired", "审批已过期"],
  ["cancelled_by_user", "任务已手动取消"],
]);

function visibleApprovalStatus(approval: ApprovalRecord): string {
  return approval.is_pending === false && approval.status === "pending" ? "expired" : approval.status;
}

export interface BriefViewState {
  taskId: string;
  payload: BriefPayload | null;
  inlineMode: boolean;
  goalExpanded: boolean;
  activeTab: "overview" | "diff" | "activity";
  diffStatOpen: boolean;
  selectedRound: "latest" | number;
  checkScope: string;
  checkOpen: Record<string, boolean>;
  showRawEvents: boolean;
  reworkOpen: boolean;
  steerDraft: string;
  notifyAfterMerge: boolean;
  notifyAfterIntervention: boolean;
  rejectArmed: boolean;
  skipReviewApprovalId: string | null;
  rollbackAction: "rework" | "prepare_approval" | null;
  rollbackDraft: string;
  rollbackRequest: RollbackRoundParams | null;
  submitting: boolean;
  submittingAction: ApprovalDecision | null;
  submittingFromDrawer: boolean;
  submittingPhase: "resolving" | "settled" | null;
  settledFeedback: { tone: "ok" | "warn"; text: string } | null;
  animateResolved: boolean;
  feedback: { tone: "ok" | "danger" | "warn"; text: string } | null;
  diffState: LazyDiffState | null;
}

interface NotifyPrefs {
  notifyAfterMerge?: boolean;
  notifyAfterMergeHint?: boolean;
  notifyAfterIntervention?: boolean;
}

const paneNotifyPrefs = new Map<string, NotifyPrefs>();

export function createBriefViewState(
  taskId: string,
  payload: BriefPayload | null,
  inlineMode: boolean
): BriefViewState {
  const prefs = paneNotifyPrefs.get(taskId) ?? {};
  if (typeof payload?.notify_after_merge === "boolean") {
    prefs.notifyAfterMergeHint = payload.notify_after_merge;
    paneNotifyPrefs.set(taskId, prefs);
  }
  return {
    taskId,
    payload,
    inlineMode,
    goalExpanded: false,
    activeTab: "overview",
    diffStatOpen: false,
    selectedRound: "latest",
    checkScope: "",
    checkOpen: {},
    showRawEvents: false,
    reworkOpen: false,
    steerDraft: "",
    notifyAfterMerge: prefs.notifyAfterMerge ?? prefs.notifyAfterMergeHint ?? true,
    notifyAfterIntervention: prefs.notifyAfterIntervention ?? true,
    rejectArmed: false,
    skipReviewApprovalId: null,
    rollbackAction: null,
    rollbackDraft: "",
    rollbackRequest: null,
    submitting: false,
    submittingAction: null,
    submittingFromDrawer: false,
    submittingPhase: null,
    settledFeedback: null,
    animateResolved: false,
    feedback: null,
    diffState: null,
  };
}

export function renderInlineTaskStatus(task: TaskRecord, onExpand: () => void): HTMLElement {
  const bar = el("div", "inline-task-bar");
  const status = bar.appendChild(el("div", "inline-task-status"));
  status.setAttribute("role", "status");
  const title = status.appendChild(el("strong", "inline-task-title", task.label || task.task_id));
  title.title = task.label ? `${task.label} · ${task.task_id}` : task.task_id;
  status.appendChild(el("span", `pill status-pill ${statusTone(task.status)}`, taskPhaseLabel(task)));

  const activity = task.live_activity;
  const startedAt = activity?.phase_started_at ?? task.created_at;
  const elapsed = typeof startedAt === "number" && Number.isFinite(startedAt)
    ? `耗时 ${formatDuration(Date.now() / 1000 - startedAt)}` : "";
  const details = [elapsed, activity?.current_action].filter(Boolean).join(" · ");
  if (details) {
    status.appendChild(el("span", "inline-task-detail muted", details)).title = details;
  }
  const expand = bar.appendChild(el("button", "btn btn-xs", "展开简报"));
  expand.type = "button";
  expand.addEventListener("click", onExpand);
  return bar;
}

function renderGoal(
  root: HTMLElement,
  prompt: string | undefined,
  state: BriefViewState,
  onFileClick: FileClickHandler
) {
  const card = root.appendChild(el("section", "card"));
  card.appendChild(el("h2", "card-title", "任务目标"));
  const body = card.appendChild(el("div", "rich-text"));
  const full = cleanPrompt(prompt);
  if (Array.from(full).length <= GOAL_PREVIEW_LENGTH) {
    renderRichSummary(body, full, onFileClick);
    return;
  }

  body.id = "brief-goal-body";
  const toggle = card.appendChild(el("button", "goal-toggle"));
  toggle.type = "button";
  toggle.setAttribute("aria-controls", body.id);
  toggle.appendChild(icons.chevronDown());
  const preview = summarizePrompt(prompt);
  const update = () => {
    renderRichSummary(body, state.goalExpanded ? full : preview, onFileClick);
    body.classList.toggle("is-clamped", !state.goalExpanded);
    const label = state.goalExpanded ? "收起目标" : "展开完整目标";
    toggle.title = label;
    toggle.setAttribute("aria-label", label);
    toggle.setAttribute("aria-expanded", String(state.goalExpanded));
  };
  toggle.addEventListener("click", () => {
    state.goalExpanded = !state.goalExpanded;
    update();
  });
  update();
}

function isRawEvent(ev: TaskEvent): boolean {
  return (
    ev.event_type === "cli_event" ||
    ev.event_type === "reviewer_event" ||
    /^CLI event #/.test(ev.message || "")
  );
}

function resolveRound(task: TaskRecord, approval: ApprovalRecord | null, selected: "latest" | number) {
  const rounds = (task.rounds || [])
    .filter((r): r is TaskRound => Number.isInteger(r?.round))
    .sort((a, b) => a.round - b.round);
  const latest = rounds.at(-1);
  const currentNum = (approval?.status !== "rework" && approval?.checkpoint_round) ||
    (Number.isInteger(task.rework_count) ? (task.rework_count as number) + 1 : latest?.round || 1);
  const current: TaskRound =
    rounds.find((r) => r.round === currentNum) || {
      round: currentNum,
      rework_count: task.rework_count,
      coder_summary: !latest ? task.final_message : null,
      steering_instruction: task.steering_messages?.at(-1)?.instruction,
      changed_files: approval?.changed_files,
      diff_stat: approval?.diff_stat,
      host_verification: !latest ? task.host_verification || task.ai_review?.host_verification : null,
      prechecks: task.active_round_prechecks ?? (!latest ? task.ai_review?.prechecks : null),
      commit_preflight: task.active_round_commit_preflight ?? (!latest ? task.ai_review?.commit_preflight : null),
      ai_review: !latest ? task.ai_review : null,
      outcome: task.status,
      usage: task.active_round_usage,
      stage_finished_at: task.active_round_stage_finished_at,
    };
  const active =
    selected === "latest"
      ? current
      : rounds.find((r) => r.round === selected) || current;
  return { rounds, active, current, isCurrent: active.round === currentNum, hasOtherRounds: rounds.some((r) => r.round !== currentNum) };
}

type PipelineState = "done" | "current" | "warn" | "stopped" | "idle";
const PIPELINE_ICONS: Partial<Record<PipelineState, () => SVGSVGElement>> = {
  done: icons.check,
  warn: icons.alertTriangle,
  stopped: icons.x,
};

function renderActivityIcon(kind: LiveActivityItem["kind"]): SVGSVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", "14.5");
  svg.setAttribute("height", "14.5");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.5");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");

  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", ACTIVITY_ICON_PATHS[kind]);
  svg.appendChild(path);
  return svg;
}

function pairActivityCommand(end: LiveActivityItem, start?: LiveActivityItem) {
  if (end.kind !== "command" || start?.kind !== "command" || end.source !== start.source) return null;
  const endBody = /^命令结束 (\S.*)$/.exec(end.summary)?.[1];
  const startBody = /^执行命令 (\S.*)$/.exec(start.summary)?.[1];
  if (!endBody || !startBody) return null;
  const sharedTarget = end.target && end.target === start.target ? end.target : null;
  if (endBody !== startBody && !sharedTarget) return null;

  const duration = end.ts - start.ts;
  return {
    text: sharedTarget ?? startBody,
    duration: Number.isFinite(end.ts) && Number.isFinite(start.ts) && Number.isFinite(duration) && duration >= 0
      ? duration : null,
  };
}

function sameFileEdit(item: LiveActivityItem, next?: LiveActivityItem): boolean {
  return item.kind === "edit" && next?.kind === "edit" && !!item.target && item.target === next.target
    && item.source === next.source && item.summary === next.summary && !/ 等 \d+ 个文件/.test(item.summary)
    && Number.isFinite(item.ts) && Number.isFinite(next.ts) && Math.floor(item.ts) === Math.floor(next.ts);
}

function renderLiveActivity(task: TaskRecord, isLive: boolean): HTMLElement {
  const activity = task.live_activity;
  const recent = [...(activity?.recent ?? [])].sort((a, b) => b.seq - a.seq);
  const card = el("section", "card live-activity");
  const top = card.appendChild(el("div", "row-between"));
  top.appendChild(el("h2", "card-title", "实时活动流"));
  const status = top.appendChild(el("div", "pill-row"));
  const tone = statusTone(task.status);
  status.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskPhaseLabel(task)));
  const clock = isLive ? renderPhaseClock(activity?.phase_started_at) : null;
  if (clock) status.appendChild(clock);

  const action = activity?.current_action;
  const firstCommand = recent.length ? pairActivityCommand(recent[0], recent[1]) : null;
  if (action && (isLive || (action !== recent[0]?.summary && action !== firstCommand?.text))) {
    const latest = recent[0];
    const displayAction = action === latest?.summary ? formatActivitySummary(latest, task.worktree_path) : action;
    const line = card.appendChild(el("p", "live-action", displayAction));
    if (displayAction !== action && latest?.target) line.title = latest.target;
  }
  if (!recent.length) {
    card.appendChild(el("p", "live-action muted", "等待活动上报"));
    return card;
  }
  const list = card.appendChild(el("ol", "live-event-list"));
  list.setAttribute("aria-label", "最近活动，最新在前");
  for (let index = 0; index < recent.length; index += 1) {
    const item = recent[index];
    const command = index === 0 ? firstCommand : pairActivityCommand(item, recent[index + 1]);
    if (command) index += 1;
    let repeats = 1;
    while (sameFileEdit(item, recent[index + 1])) {
      index += 1;
      repeats += 1;
    }
    const kind = Object.hasOwn(ACTIVITY_LABELS, item.kind) ? item.kind : null;
    const label = kind ? ACTIVITY_LABELS[kind] : "活动";
    const source = Object.hasOwn(ACTIVITY_SOURCES, item.source) ? ACTIVITY_SOURCES[item.source] : item.source;
    const commandStart = item.kind === "command" && item.summary.startsWith("执行命令 ");
    const row = list.appendChild(el("li", `live-event${commandStart ? " is-command-start" : ""}`));
    const rail = row.appendChild(el("span", "live-event-rail"));
    const icon = rail.appendChild(el("span", `live-event-icon kind-${item.kind}`));
    icon.title = `${label} · ${source}`;
    icon.setAttribute("role", "img");
    icon.setAttribute("aria-label", label);
    icon.appendChild(renderActivityIcon(kind ?? "tool"));

    const detail = row.appendChild(el("span", "live-event-detail"));
    detail.appendChild(el("span", `live-event-source${item.source === "reviewer" ? " is-reviewer" : ""}`, source));
    const summaryText = command?.text ?? formatActivitySummary(item, task.worktree_path);
    const summary = detail.appendChild(el("span", `live-event-summary${kind === "command" ? " mono is-command" : ""}`, summaryText));
    if (item.target) summary.title = item.target;
    if (repeats > 1) {
      const count = detail.appendChild(el("span", "live-event-repeat mono", `×${repeats}`));
      count.title = `同一秒内重复编辑 ${repeats} 次`;
    }
    if (command?.duration != null) {
      detail.appendChild(el("span", "live-event-duration mono", `${command.duration.toFixed(1)}s`));
    }

    const time = row.appendChild(el("time", "live-event-time muted mono", formatTime24(item.ts)));
    const fullTime = formatFullDateTime(item.ts);
    if (fullTime) time.title = fullTime;
  }
  return card;
}

function renderPipeline(
  task: TaskRecord,
  approval: ApprovalRecord | null,
  { rounds, active, isCurrent }: ReturnType<typeof resolveRound>
): HTMLElement {
  const pipeline = el("ol", "pipeline");
  pipeline.setAttribute("aria-label", "执行阶段");
  const step = (label: string, state: PipelineState, detail: string, ts?: number, current = state === "current") => {
    const item = pipeline.appendChild(el("li", `pipeline-step step-${state}`));
    if (current) item.setAttribute("aria-current", "step");
    let shortTime = "";
    if (!current && state !== "current" && state !== "idle") {
      const epoch = ts === 0 ? new Date(0) : undefined;
      shortTime = epoch?.toTimeString().slice(0, 5) ?? formatShortTime(ts);
      if (shortTime) {
        const exactTime = epoch?.toLocaleTimeString([], {
          hour: "2-digit", minute: "2-digit", second: "2-digit",
        }) ?? formatTime(ts);
        item.title = `${label} · ${detail}（完成于 ${exactTime}）`;
      }
    }
    const icon = item.appendChild(el("span", "pipeline-icon"));
    icon.setAttribute("aria-hidden", "true");
    const renderIcon = PIPELINE_ICONS[state];
    if (renderIcon) icon.appendChild(renderIcon());
    const text = item.appendChild(el("span", "pipeline-text"));
    text.appendChild(el("strong", "", label));
    const description = text.appendChild(el("span", "pipeline-detail mono"));
    description.appendChild(el("span", "pipeline-status", detail.replaceAll(" · ", " ·\u00a0")));
    if (shortTime) description.appendChild(el("time", "pipeline-time", shortTime));
  };

  const outcome = isCurrent ? task.status : active.outcome;
  const queued = outcome === "queued";
  const running = outcome === "running";
  const stopped = outcome === "failed" || outcome === "cancelled";
  const completed = outcome === "completed" || outcome === "auto_approved";
  const events = task.events || [];
  const approvalHistory = task.approval_history ?? [];
  const roundApprovals = isCurrent ? [] : approvalHistory.filter((entry) => entry.round === active.round);
  const roundRework = roundApprovals.findLast((entry) => entry.status === "rework");
  const reworkEvent = !isCurrent && events.findLast((event, index) => {
    const rollback = event.event_type === "round_rolled_back" && event.data?.mode === "rework";
    if (!rollback && event.event_type !== "rework_requested") return false;
    const approvalId = rollback ? event.data?.previous_approval_id : event.data?.approval_id;
    if (typeof approvalId === "string") {
      const resolved = approvalHistory.find((entry) => entry.approval_id === approvalId);
      if (resolved) return resolved.round === active.round && resolved.status === "rework";
      const restoredRound = events.findLast((earlier, earlierIndex) => earlierIndex < index &&
        earlier.event_type === "round_rolled_back" && earlier.data?.approval_id === approvalId
      )?.data?.target_round;
      if (typeof restoredRound === "number") return restoredRound === active.round;
    }
    // A direct rollback closes the approval of the round being left.
    return (event.data?.rework_count ?? (rollback ? event.data?.target_round : undefined)) === active.round;
  });
  const reworked = outcome === "auto_rework" || outcome === "rework_requested" ||
    (!isCurrent && outcome === "waiting_for_approval" && Boolean(roundRework || reworkEvent));
  const previousEnd = rounds.find((round) => round.round === active.round - 1)?.finished_at;
  const roundEvents = !queued && (isCurrent || active.finished_at != null)
    ? events.filter(({ timestamp }) =>
        (previousEnd == null || (timestamp ?? 0) > previousEnd) &&
        (active.finished_at == null || (timestamp != null && timestamp <= active.finished_at))
      )
    : [];
  const precheckStarted = (isCurrent && task.live_activity?.phase === "prechecking")
    || roundEvents.some((event) => event.event_type === "precheck_started");
  const prechecks = active.prechecks ?? active.ai_review?.prechecks;
  const commitPreflight = active.commit_preflight ?? active.ai_review?.commit_preflight;
  const commitPreflightStarted = (isCurrent && task.live_activity?.phase === "commit_preflight")
    || roundEvents.some((event) => event.event_type === "commit_preflight_started");
  const verifyStarted = roundEvents.some((event) => event.event_type === "host_verify_started");
  const verifyFinished = roundEvents.findLast((event) => event.event_type === "host_verify_completed");
  const verification = active.host_verification ?? active.ai_review?.host_verification;
  const passed = verification?.all_passed ?? verifyFinished?.data?.all_passed;
  const review = active.ai_review;
  const readOnly = (task.cli_spec?.role === "reviewer" || task.cli_spec?.sandbox === "read-only")
    && !task.worktree_path && !task.worktree_branch && !approval?.changed_files?.length
    && !rounds.some((round) => round.changed_files?.length);
  const reviewReported = Boolean(review?.verdict || review?.summary || review?.risk_level || review?.tests_passed != null);
  const reviewerStarted = (isCurrent && task.live_activity?.phase === "reviewing")
    || roundEvents.some((event) => event.event_type === "reviewer_event");
  const policyOnly = !reviewReported && review?.decision === "escalated";
  const stages = active.stage_finished_at;
  const coderFinishedAt = typeof stages?.coder === "number" && Number.isFinite(stages.coder) ? stages.coder : undefined;
  const executionDone = Boolean(
    prechecks || precheckStarted || commitPreflight || commitPreflightStarted || verification || verifyStarted || verifyFinished ||
    reviewReported || reviewerStarted || policyOnly ||
    completed || reworked || outcome === "waiting_for_approval" || (running && coderFinishedAt != null)
  );

  const dispatchAt = stages?.dispatch ?? (active.round === 1 ? task.created_at : active.started_at);
  const coderAt = coderFinishedAt ?? ((executionDone || stopped)
    ? roundEvents.find((event) => event.timestamp != null &&
        ["precheck_started", "commit_preflight_started", "host_verify_started"].includes(event.event_type))?.timestamp
      ?? roundEvents.findLast((event) => event.event_type === "cli_event")?.timestamp
    : undefined);
  const precheckAt = stages?.precheck ?? roundEvents.findLast((event) => event.event_type === "precheck_completed")?.timestamp;
  const commitPreflightAt = stages?.commit_preflight
    ?? roundEvents.findLast((event) => event.event_type === "commit_preflight_completed")?.timestamp;
  const verifyAt = stages?.verify ?? verifyFinished?.timestamp;
  const reviewerAt = stages?.reviewer ?? roundEvents.findLast((event) => event.event_type === "reviewer_event")?.timestamp
    ?? (readOnly && completed ? active.finished_at : undefined);
  const approvalStatus = approval && visibleApprovalStatus(approval);
  const approvalDecision = isCurrent && approval
    ? approvalHistory.find((entry) => entry.approval_id === approval.approval_id) : undefined;
  // Legacy rollback records retain the rework approval after advancing the round counter.
  const approvalRound = approvalDecision?.round ?? approval?.checkpoint_round ??
    (approvalStatus === "rework" ? task.rework_count : active.round);
  const showsApprovalDecision = isCurrent && approvalRound === active.round &&
    !(stopped && approval?.status === "pending") &&
    approvalStatus && approvalStatus !== "pending" && approvalStatus !== "continued";
  const roundDecision = reworked ? roundRework : roundApprovals.findLast((entry) => entry.status !== "continued");
  const decision = showsApprovalDecision ? approvalDecision : roundDecision;
  const decisionAt = decision?.resolved_at ?? stages?.decision ??
    (showsApprovalDecision ? approval?.resolved_at : undefined) ??
    (reworked && reworkEvent ? reworkEvent.timestamp : undefined) ??
    (active.outcome !== "waiting_for_approval" && (completed || outcome === "auto_rework") ? active.finished_at : undefined);

  const dispatchDetail = isCurrent ? taskPhaseLabel(task) : "排队中";
  step("派单", queued ? "current" : "done", queued ? dispatchDetail : "已派单", dispatchAt);
  if (!readOnly) {
    const label = task.kind === "cli_exec" ? "Coder" : "任务执行";
    if (executionDone) step(label, "done", "已结束", coderAt);
    else if (running) step(label, "current", "执行中");
    else if (stopped) step(label, "stopped", "已中断", coderAt);
    else step(label, "idle", "待执行");
  }
  if (prechecks) {
    step("增量静态预检", prechecks.all_passed ? "done" : "warn",
      `${prechecks.passed_count} 通过 · ${prechecks.failed_count} 失败`, precheckAt);
  } else if (precheckStarted && (running || stopped)) {
    step("增量静态预检", stopped ? "stopped" : "current", stopped ? "已中断" : "预检中");
  }
  if (commitPreflight) {
    const detail = commitPreflight.all_passed ? "已通过" : commitPreflight.action === "escalate" ? "需人工处理" : "未通过";
    step("提交预检", commitPreflight.all_passed ? "done" : "warn", detail, commitPreflightAt);
  } else if (commitPreflightStarted && (running || stopped)) {
    step("提交预检", stopped ? "stopped" : "current", stopped ? "已中断" : "预检中");
  }
  if ((!readOnly && task.kind === "cli_exec") || verification || verifyStarted || verifyFinished) {
    const policyVerifyCommands = task.cli_spec?.review_policy?.verify_commands;
    const hasExplicitVerify = Boolean(
      task.cli_spec?.verify_commands?.length ||
      (Array.isArray(policyVerifyCommands) && policyVerifyCommands.length)
    );
    const verifyBypassed = Boolean(
      (isCurrent && approval?.review_bypassed && approval.missing_gates?.includes("host_verification")) || policyOnly
    );
    const verifyNotConfigured = task.cli_spec?.auto_review !== true && !hasExplicitVerify;
    const verifyPassedThrough = !queued && !running && !stopped && !verifyBypassed;
    if (passed === true) step("验证", "done", "已通过", verifyAt);
    else if (passed === false) step("验证", "warn", "未通过", verifyAt);
    else if (verifyStarted && !reviewerStarted && !verifyFinished && running) step("验证", "current", "验证中");
    else if (verifyStarted && !reviewerStarted && !verifyFinished && stopped) step("验证", "stopped", "已中断");
    else if (verifyNotConfigured && !verifyBypassed) step("验证", "idle", "跳过");
    else if (queued || running) step("验证", "idle", "待验证");
    else if (verifyPassedThrough) step("验证", "idle", "跳过");
    else step("验证", "idle", "未执行");
  }
  if (policyOnly) {
    step("策略拦截", "warn", "已升级人工");
  } else if (readOnly || reviewReported || reviewerStarted || task.cli_spec?.auto_review === true) {
    const research = readOnly && task.cli_spec?.role === "researcher";
    const stage = research ? "只读调研" : "Reviewer";
    if (reviewReported || (readOnly && completed)) {
      const verdict = review?.verdict;
      step(stage, verdict && verdict !== "approve" ? "warn" : "done",
        (verdict && VERDICT_LABELS[verdict]) || "已结束", reviewerAt);
    } else if (running && (reviewerStarted || readOnly)) {
      step(stage, "current", research ? "调研中" : "审查中");
    } else if (stopped && (reviewerStarted || readOnly)) {
      step(stage, "stopped", "已中断", reviewerAt);
    } else {
      const action = research ? "调研" : "审查";
      step(stage, "idle", (queued || running ? "待" : "未") + action);
    }
  }

  if (showsApprovalDecision) {
    step(approvalStatus === "approved" ? "完成" : "人工定夺",
      approvalStatus === "approved" ? "done" : "stopped",
      review?.decision === "auto_approved" ? DECISION_LABELS.auto_approved : DECISION_LABELS[approvalStatus] || approvalStatus,
      decisionAt);
  } else if (reworked) {
    step("返工", "warn", "已转入返工", decisionAt);
  } else if (outcome === "waiting_for_approval") {
    step("人工定夺", "warn", isCurrent ? "待你定夺" : "曾进入审批", decisionAt, isCurrent);
  } else if (completed) {
    step("完成", "done", "执行结束", decisionAt);
  } else if (stopped) {
    const wasWaiting = active.outcome === "waiting_for_approval";
    const restoredApproval = isCurrent && approval?.status === "pending" && approval.checkpoint_round === active.round;
    let stoppedAt = stages?.decision;
    if (outcome === "cancelled" && (wasWaiting || restoredApproval)) {
      const approvalEvent = approval && events.findLast(({ event_type, data, timestamp }) =>
        timestamp != null && data?.approval_id === approval.approval_id && (restoredApproval
          ? event_type === "round_rolled_back" && data.mode === "prepare_approval"
          : event_type === "waiting_for_approval")
      );
      const waitingAt = Math.max(
        restoredApproval ? 0 : active.finished_at ?? 0, approval?.created_at ?? 0, approvalEvent?.timestamp ?? 0,
      );
      stoppedAt = events.findLast(({ event_type, timestamp }) =>
        event_type === "cancelled" && timestamp != null && waitingAt > 0 && timestamp > waitingAt
      )?.timestamp;
    } else if (!wasWaiting) {
      stoppedAt ??= active.finished_at;
    }
    step("执行结束", "stopped", taskStatusLabel(outcome), stoppedAt);
  } else {
    step(readOnly ? "完成" : "人工定夺", "idle", "待处理");
  }
  return pipeline;
}

function formatVerifyContext(taskId: string, results: HostVerificationResult[]): string {
  const commands = results.map((r) => {
    const cmd = Array.isArray(r.command) ? r.command.join(" ") : r.command;
    const status = r.cancelled ? "cancelled" : r.timed_out ? "timed_out" : r.passed ? "passed" : "failed";
    return [
      `command: ${cmd}`,
      `status: ${status} (returncode=${r.returncode ?? "null"})`,
      "output_tail:",
      (r.output_tail || "(no output)").slice(-3600),
    ].join("\n");
  });
  return [`[Ajia Harness Host Verification] task_id=${taskId}`, ...commands].join("\n\n");
}

function formatReviewContext(taskId: string, review: AiReview): string {
  const parts = [
    `[Ajia Harness AI Review] task_id=${taskId}`,
    `verdict=${review.verdict || "unknown"} decision=${review.decision || "unknown"} risk=${review.risk_level || "unknown"}`,
  ];
  if (review.summary) parts.push(`summary:\n${review.summary}`);
  if (review.escalation_reason) parts.push(`escalation_reason:\n${review.escalation_reason}`);
  if (review.rework_instruction) parts.push(`rework_instruction:\n${review.rework_instruction}`);
  const out = parts.join("\n");
  return out.length > 4000 ? out.slice(0, 4000) + "\n... [truncated]" : out;
}

function renderApprovalReason(container: HTMLElement, reason: ApprovalReason, isPending = false): void {
  const manual = reason.kind === "manual";
  const alert = container.appendChild(el("div", `alert escalation-callout ${manual ? "is-manual" : "warn"}`));
  if (isPending && !manual) alert.setAttribute("role", "alert");
  alert.appendChild(el("span", "escalation-icon")).appendChild(manual ? icons.infoCircle() : icons.alertTriangle());
  const message = alert.appendChild(el("div"));
  message.appendChild(el("strong", "", reason.label));
  message.appendChild(document.createTextNode(reason.text));
}

type CheckTone = "ok" | "warn" | "danger" | "muted";

const CHECK_ICONS: Record<CheckTone, () => SVGSVGElement> = {
  ok: icons.checkCircle, warn: icons.alertTriangle, danger: icons.xCircle, muted: icons.infoCircle,
};

function checkDuration(seconds?: number): string {
  return seconds != null && Number.isFinite(seconds) && seconds >= 0
    ? `${Number(seconds.toFixed(2))}s` : "";
}

function sumCheckDurations(results: { duration_sec?: number }[]): number {
  return results.reduce((total, result) => {
    const seconds = result.duration_sec;
    return seconds != null && Number.isFinite(seconds) && seconds > 0 ? total + seconds : total;
  }, 0);
}

function resultStatus(result: Omit<HostVerificationResult, "command">): string {
  return result.cancelled ? "已取消" : result.timed_out ? "超时" : result.passed ? "通过" : "失败";
}

function renderCheckResult(
  body: HTMLElement,
  title: string,
  result: Omit<HostVerificationResult, "command">,
  matchedFiles?: string[],
  attach?: HTMLButtonElement
): void {
  const entry = body.appendChild(el("div", "check-result"));
  const head = entry.appendChild(el("div", "check-result-head"));
  head.appendChild(el("strong", "check-command mono", title));
  const tone = result.cancelled || result.timed_out ? "warn" : result.passed ? "ok" : "danger";
  const status = head.appendChild(el("span", `pill check-badge ${tone}`));
  status.append(CHECK_ICONS[tone](), document.createTextNode(resultStatus(result)));
  const meta = [
    result.returncode != null ? `退出码 ${result.returncode}` : "",
    checkDuration(result.duration_sec),
  ].filter(Boolean).join(" · ");
  if (meta) head.appendChild(el("span", "muted mono", meta));
  if (attach) head.appendChild(attach);
  if (matchedFiles) entry.appendChild(el("div", "muted small", `命中文件：${matchedFiles.join("、")}`));
  entry.appendChild(el("pre", "raw-pre", result.output_tail || "（无输出）"));
}

function renderChecksCard(
  container: HTMLElement,
  taskId: string,
  active: TaskRound,
  openRows: BriefViewState["checkOpen"],
  host: HostBridge,
  onFileClick: FileClickHandler,
  onNotice: (tone: "ok" | "danger", message: string) => void
): void {
  const prechecks = active.prechecks ?? active.ai_review?.prechecks;
  const preflight = active.commit_preflight ?? active.ai_review?.commit_preflight;
  const verification = active.host_verification ?? active.ai_review?.host_verification;
  const review = active.ai_review;
  // A review envelope can carry check results without a review or policy decision.
  const hasReview = Boolean(review && (review.verdict || review.summary || review.decision ||
    review.risk_level || review.tests_passed != null || review.escalation_reason || review.rework_instruction));
  if (!prechecks && !preflight && !verification && !hasReview) return;

  const card = container.appendChild(el("section", "brief-section checks-card"));
  card.appendChild(el("h3", "brief-section-title", "自动化检查"));
  const list = card.appendChild(el("div", "check-list"));

  const attachButton = (label: string, getText: () => string) => {
    const button = el("button", "btn btn-xs", "附带给对话");
    button.type = "button";
    button.setAttribute("aria-label", `附带${label}`);
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      try {
        if (await host.attachModelContext(label, getText())) {
          onNotice("ok", `已附带到输入框上下文：${label}`);
        }
      } catch (error) {
        onNotice("danger", `附带失败：${String(error)}`);
      }
    });
    return button;
  };

  const addRow = (key: string, title: string, options: {
    label: string;
    tone: CheckTone;
    defaultOpen: boolean;
    duration?: number;
    getText: () => string;
  }): HTMLElement => {
    const row = list.appendChild(el("details", `check-row tone-${options.tone}`));
    row.open = openRows[key] ?? options.defaultOpen;
    let lastOpen = row.open;
    row.addEventListener("toggle", () => {
      // Setting the initial open state can also dispatch a toggle event.
      if (row.open === lastOpen) return;
      lastOpen = row.open;
      openRows[key] = row.open;
    });

    const summary = row.appendChild(el("summary", "check-summary"));
    const main = summary.appendChild(el("span", "check-main"));
    main.appendChild(el("span", "check-icon")).appendChild(CHECK_ICONS[options.tone]());
    main.appendChild(el("strong", "check-title", title));
    main.appendChild(el("span", `pill check-badge ${options.tone}`, options.label));
    const meta = summary.appendChild(el("span", "check-meta"));
    const duration = checkDuration(options.duration);
    if (duration && options.duration !== 0) meta.appendChild(el("span", "muted mono", duration));
    if (host.canUpdateContext()) meta.appendChild(attachButton(`${title} (${taskId})`, options.getText));
    meta.appendChild(el("span", "check-chevron")).appendChild(icons.chevronRight());
    return row.appendChild(el("div", "check-body"));
  };

  if (prechecks) {
    const counts = `${prechecks.passed_count} 通过 · ${prechecks.failed_count} 失败`;
    const body = addRow("prechecks", "增量静态预检", {
      label: counts,
      tone: prechecks.all_passed ? "ok" : prechecks.action === "warn" ? "warn" : "danger",
      defaultOpen: !prechecks.all_passed,
      duration: sumCheckDurations(prechecks.results),
      getText: () => [
        `增量静态预检 (${taskId}) · ${counts}`,
        ...prechecks.results.map((item) =>
          `- ${item.name}（${resultStatus(item)}）\n$ ${item.command.join(" ")}\n命中文件：${item.matched_files.join("、")}\n${item.output_tail}`
        ),
      ].join("\n\n"),
    });
    for (const item of prechecks.results) {
      const title = item.command.length ? `$ ${item.command.join(" ")} · ${item.name}` : item.name;
      renderCheckResult(body, title, item, item.matched_files);
    }
  }

  if (preflight) {
    const body = addRow("commitPreflight", "提交预检", {
      label: preflight.all_passed ? "通过" : "需处理",
      tone: preflight.all_passed ? "ok" : "danger",
      defaultOpen: !preflight.all_passed,
      duration: sumCheckDurations(preflight.results),
      getText: () => [
        `提交预检 (${taskId})`,
        preflight.commit_subject,
        preflight.reason,
        ...preflight.results.map((hook) => `- ${hook.name}（${resultStatus(hook)}）\n${hook.output_tail}`),
      ].filter(Boolean).join("\n\n"),
    });
    body.appendChild(el("div", "mono", preflight.commit_subject));
    if (preflight.reason) body.appendChild(el("pre", "raw-pre", preflight.reason));
    for (const hook of preflight.results) renderCheckResult(body, hook.name, hook);
  }

  if (verification) {
    const results = verification.results ?? [];
    const status = verification.all_passed === true ? "通过" : verification.all_passed === false ? "未通过" : "未执行";
    const counts = verification.passed_count != null && verification.total != null
      ? `${verification.passed_count}/${verification.total} ` : "";
    const body = addRow("hostVerification", "宿主机验证", {
      label: counts + status,
      tone: verification.all_passed === true ? "ok" : verification.all_passed === false ? "danger" : "muted",
      defaultOpen: verification.all_passed === false,
      duration: sumCheckDurations(results),
      getText: () => {
        const failed = results.filter((result) => !result.passed || result.cancelled || result.timed_out);
        const selected = verification.all_passed === true || !failed.length ? results : failed;
        return [
          `宿主机验证 (${taskId}) · ${counts}${status}`,
          formatVerifyContext(taskId, selected),
        ].join("\n\n");
      },
    });
    for (const result of results) {
      const cmd = Array.isArray(result.command) ? result.command.join(" ") : result.command;
      const attach = results.length > 1 && host.canUpdateContext()
        ? attachButton(`验证${resultStatus(result)}：${cmd.slice(0, 40)}`, () => formatVerifyContext(taskId, [result]))
        : undefined;
      renderCheckResult(body, `$ ${cmd}`, result, undefined, attach);
    }
  }

  if (review && hasReview) {
    const escalated = review.decision === "escalated";
    const defaultOpen = review.verdict !== "approve" || escalated || Boolean(review.escalation_reason) || Boolean(review.rework_instruction);
    const decision = escalated ? "策略已转人工" : review.decision && (DECISION_LABELS[review.decision] || review.decision);
    const verdict = review.verdict && (VERDICT_LABELS[review.verdict] || review.verdict);
    const risk = review.risk_level && (RISK_LABELS[review.risk_level] || `风险 ${review.risk_level}`);
    const agreesOnEscalation = review.verdict === "escalate" && escalated;
    const outcome = agreesOnEscalation ? verdict
      : [verdict && `Reviewer ${verdict}`, decision].filter(Boolean).join(" · ") || "待审查";
    const usage = active.usage?.reviewer;
    const body = addRow("aiReview", "AI 审查", {
      label: [risk, outcome].filter(Boolean).join(" · "),
      tone: review.verdict === "reject" ? "danger" : defaultOpen ? "warn" : "ok",
      defaultOpen,
      duration: usage?.duration_sec,
      getText: () => formatReviewContext(taskId, review),
    });
    const model = review.reviewer_model || review.model;
    const effort = review.reviewer_effort || review.effort;
    const meta = [
      model && `$ ${model}`,
      effort && `effort=${effort}`,
      usage && (usage.input_tokens || usage.output_tokens) &&
        `${usage.input_tokens} in · ${usage.output_tokens} out tokens`,
    ].filter(Boolean).join(" · ");
    if (meta) body.appendChild(el("div", "muted mono small", meta));
    if (agreesOnEscalation) body.appendChild(el("div", "muted small", DECISION_LABELS.escalated));
    if (review.summary) {
      renderRichSummary(body.appendChild(el("div", "rich-text")), review.summary, onFileClick);
    }
    if (review.escalation_reason && review.escalation_reason !== review.summary) {
      renderApprovalReason(body, { kind: "escalation", label: "升级人工原因：", text: review.escalation_reason });
    }
    if (review.rework_instruction) {
      const rework = body.appendChild(el("div", "sub-box"));
      rework.appendChild(el("div", "label", "Reviewer 返工建议"));
      renderRichSummary(rework.appendChild(el("div", "rich-text")), review.rework_instruction, onFileClick);
    }
  }
}

export interface BriefCallbacks {
  watching: boolean;
  onToggleWatch: () => void;
  rpc: HarnessRpc;
  host: HostBridge;
  onBackToDashboard: () => void;
  onRefresh: (afterDecision?: boolean) => Promise<void>;
  onRerender: () => void;
}

function renderNotifyToggle(state: BriefViewState, forIntervention = false): HTMLElement {
  const field = forIntervention ? "notifyAfterIntervention" : "notifyAfterMerge";
  const label = el("label", "checkbox-label");
  const checkbox = el("input");
  checkbox.type = "checkbox";
  checkbox.checked = state[field];
  checkbox.addEventListener("change", () => {
    state[field] = checkbox.checked;
    paneNotifyPrefs.set(state.taskId, { ...paneNotifyPrefs.get(state.taskId), [field]: checkbox.checked });
  });
  label.append(checkbox, document.createTextNode(forIntervention ? "操作后通知主对话" : "合入后通知主对话继续"));
  return label;
}

function renderRollbackActions(
  task: TaskRecord & { last_event_seq?: number }, round: number, isPending: boolean, state: BriefViewState, cb: BriefCallbacks
): HTMLElement {
  const submit = async (mode: "rework" | "prepare_approval") => {
    if (state.submitting) return;
    const note = mode === "rework" ? state.rollbackDraft.trim() || null : null;
    let request = state.rollbackRequest;
    if (!request || request.task_id !== task.task_id || request.target_round !== round ||
        request.mode !== mode || request.steer_note !== note || request.expected_event_seq !== task.last_event_seq) {
      request = {
        task_id: task.task_id, target_round: round, mode, steer_note: note, expected_event_seq: task.last_event_seq,
        request_id: globalThis.crypto?.randomUUID?.() ?? `rollback-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      };
      state.rollbackRequest = request;
    }
    state.submitting = true;
    state.rollbackAction = null;
    state.feedback = null;
    cb.onRerender();
    try {
      const result = await cb.rpc.rollbackRound(request);
      if (!result.ok || result.error || !result.task) {
        state.feedback = { tone: "danger", text: `回退失败：${result.error || "未知错误"}` };
        return;
      }
      state.rollbackRequest = null;
      state.selectedRound = "latest";
      state.rollbackDraft = "";
      state.reworkOpen = false;
      state.steerDraft = "";
      state.rejectArmed = false;
      state.diffState = null;
      const outcome = mode === "rework"
        ? `已回退至 R${round} 并排队返工。`
        : `已恢复 R${round} 快照并生成新审批单。`;
      state.feedback = { tone: "ok", text: outcome };
      await cb.onRefresh();
      if (state.notifyAfterIntervention && cb.host.canMessage()) {
        try {
          const followup = mode === "rework" ? "请使用 wait_cli_task 跟进新轮次。" : "请在任务简报中查看新审批单。";
          const notified = await cb.host.sendConversationMessage(
            `[Ajia Harness] 任务 ${task.task_id}（${task.label}）${outcome}${followup}`
          );
          if (notified) state.feedback = { tone: "ok", text: outcome + " 已通知主对话。" };
        } catch {
          // A host notification does not affect the restored worktree.
        }
      }
    } catch (err) {
      state.feedback = { tone: "danger", text: `回退调用异常：${String(err)}` };
    } finally {
      state.submitting = false;
      cb.onRerender();
    }
  };

  const card = el("div", "checkpoint-actions");
  card.appendChild(el("div", "label", "Checkpoint 回退"));
  const actions = card.appendChild(el("div", "action-row"));
  const reworkOpen = state.rollbackAction === "rework";
  const rework = actions.appendChild(el("button", "btn btn-sm", `回退到 R${round} 并返工`));
  rework.type = "button";
  rework.disabled = state.submitting;
  rework.setAttribute("aria-expanded", String(reworkOpen));
  rework.addEventListener("click", () => {
    if (state.rollbackRequest?.mode === "prepare_approval") state.rollbackRequest = null;
    state.rollbackAction = reworkOpen ? null : "rework";
    cb.onRerender();
    if (!reworkOpen) document.getElementById("checkpoint-steer-draft")?.focus();
  });

  const armed = state.rollbackAction === "prepare_approval";
  const prepare = actions.appendChild(el(
    "button", `btn btn-sm${armed ? " btn-warn" : ""}`,
    armed ? `确认恢复 R${round} 并待批` : `恢复 R${round} 快照直接待批`
  ));
  prepare.type = "button";
  prepare.disabled = state.submitting;
  prepare.addEventListener("click", () => {
    if (state.rollbackRequest?.mode === "rework") state.rollbackRequest = null;
    if (armed) {
      void submit("prepare_approval");
    } else {
      state.rollbackAction = "prepare_approval";
      cb.onRerender();
      document.getElementById("checkpoint-prepare")?.focus();
    }
  });
  prepare.id = "checkpoint-prepare";
  if (!isPending && cb.host.canMessage()) actions.appendChild(renderNotifyToggle(state, true));

  if (reworkOpen) {
    const drawer = card.appendChild(el("div", "rework-drawer"));
    const label = drawer.appendChild(el("label", "label", "返工指引（选填）"));
    label.htmlFor = "checkpoint-steer-draft";
    const input = drawer.appendChild(el("textarea", "textarea"));
    input.id = label.htmlFor;
    input.rows = 2;
    input.value = state.rollbackDraft;
    input.addEventListener("input", () => {
      if (state.rollbackRequest && state.rollbackRequest.steer_note !== (input.value.trim() || null)) {
        state.rollbackRequest = null;
      }
      state.rollbackDraft = input.value;
    });
    const confirm = drawer.appendChild(el("button", "btn btn-sm btn-warn", `确认回退到 R${round} 并返工`));
    confirm.type = "button";
    confirm.disabled = state.submitting;
    confirm.addEventListener("click", () => void submit("rework"));
  }
  if (armed) card.appendChild(el("div", "alert warn", `再次点击将用 R${round} 快照替换当前工作区，并生成新审批单。`));
  return card;
}

function iconButton(className: string, label: string, icon: SVGSVGElement): HTMLButtonElement {
  const button = el("button", `${className} icon-label`);
  button.type = "button";
  button.append(icon, document.createTextNode(label));
  return button;
}

function renderFeedback(root: HTMLElement, state: BriefViewState, refresh: HTMLButtonElement): void {
  if (!state.feedback) return;
  const { tone, text } = state.feedback;
  const toast = root.appendChild(el("div", `toast-banner tone-${tone}`));
  const message = toast.appendChild(el("div", "toast-message"));
  message.setAttribute("role", tone === "danger" ? "alert" : "status");
  message.append(tone === "ok" ? icons.checkCircle() : icons.alertTriangle(), el("span", "", text));
  const dismiss = toast.appendChild(el("button", "btn btn-sm dashboard-action toast-dismiss"));
  dismiss.type = "button";
  dismiss.title = "关闭提示";
  dismiss.setAttribute("aria-label", "关闭提示");
  dismiss.appendChild(icons.close());
  dismiss.addEventListener("click", () => {
    state.feedback = null;
    if (document.activeElement === dismiss) refresh.focus({ preventScroll: true });
    toast.remove();
  });
}

function renderPendingApproval(
  root: HTMLElement, task: TaskRecord, approval: ApprovalRecord, review: AiReview | null | undefined,
  state: BriefViewState, cb: BriefCallbacks
): void {
  const reviewBypassed = approval.review_bypassed === true;
  const mergeError = task.merge_error?.trim();
  const skipArmed = state.skipReviewApprovalId === approval.approval_id;
  if (state.submittingPhase === "settled" && state.settledFeedback) {
    const { tone, text } = state.settledFeedback;
    const settled = root.appendChild(el("section", `card spotlight is-settled tone-${tone}`));
    settled.setAttribute("role", "status");
    const status = settled.appendChild(el("div", "approval-step icon-label"));
    status.append(tone === "ok" ? icons.checkCircle() : icons.infoCircle(), el("strong", "", text));
    status.appendChild(el("span", "muted approval-sync", "正在同步最新状态…"));
    return;
  }

  const activeAction = state.submittingPhase === "resolving" ? state.submittingAction : null;
  const spot = root.appendChild(el("section", `card spotlight tone-warn is-pending${activeAction ? " is-submitting" : ""}`));
  const toolbar = spot.appendChild(el("div", "row-between spotlight-toolbar"));
  const titleGroup = toolbar.appendChild(el("div", "pill-row spotlight-head"));
  titleGroup.appendChild(el("h2", "card-title", "待定夺焦点"));
  const status = titleGroup.appendChild(el("span", "pill status-pill warn", DECISION_LABELS[approval.status] || approval.status));
  if (approval.resolution_source) status.title = approval.resolution_source;
  if (typeof approval.remaining_sec === "number") {
    const countdown = el("span", "pill countdown-pill warn", `剩余 ${formatDuration(approval.remaining_sec)}`);
    countdown.id = "brief-countdown";
    titleGroup.appendChild(countdown);
  }
  if (activeAction) {
    const step = spot.appendChild(el("div", "approval-step muted", APPROVAL_STEPS[activeAction].active));
    step.setAttribute("role", "status");
  }
  if (reviewBypassed) {
    const warning = spot.appendChild(el("div", "alert warn review-gate-warning",
      `当前改动因${reviewGateReason(approval)}。`));
    warning.setAttribute("role", "alert");
  }

  const reason = resolveApprovalReason(task, approval, review);
  const coveredByWarning = (reviewBypassed || mergeError) && !resolveExplicitEscalationReason(task, approval, review);
  if (reason && !coveredByWarning) renderApprovalReason(spot, reason, true);

  const decisionButton = (
    decision: ApprovalDecision, className: string, label: string, icon: () => SVGSVGElement, fromDrawer = false
  ) => {
    const isActive = activeAction === decision && state.submittingFromDrawer === fromDrawer;
    const spinner = isActive ? icons.loader() : icon();
    if (isActive) spinner.classList.add("is-spinning");
    const button = iconButton(className, isActive
      ? (fromDrawer ? "正在发送返工…" : APPROVAL_STEPS[decision].button) : label, spinner);
    button.disabled = state.submitting;
    if (isActive) button.classList.add("approval-action-active");
    return button;
  };

  const clearSubmission = () => {
    state.submitting = false;
    state.submittingAction = null;
    state.submittingFromDrawer = false;
    state.submittingPhase = null;
    state.settledFeedback = null;
  };

  const submitDecision = async (decision: ApprovalDecision, note?: string, fromDrawer = false) => {
    if (state.submitting) return;
    if (decision === "approve" && reviewBypassed && !skipArmed) {
      state.skipReviewApprovalId = approval.approval_id;
      state.rejectArmed = false;
      state.feedback = { tone: "warn", text: "警告：将跳过剩余验证与审查直接合入，再次点击确认。" };
      cb.onRerender();
      return;
    }
    if (decision === "reject" && !state.rejectArmed) {
      state.skipReviewApprovalId = null;
      state.rejectArmed = true;
      state.feedback = { tone: "warn", text: "再次点击「确认否定并丢弃」将永久丢弃该工作树改动。" };
      cb.onRerender();
      return;
    }
    if (decision === "rework" && !(note || "").trim()) {
      state.feedback = { tone: "warn", text: "请输入具体的返工指引后再提交。" };
      cb.onRerender();
      return;
    }
    state.submitting = true;
    state.submittingAction = decision;
    state.submittingFromDrawer = fromDrawer;
    state.submittingPhase = "resolving";
    state.rejectArmed = false;
    state.skipReviewApprovalId = null;
    state.feedback = null;
    cb.onRerender();
    let refreshed = false;
    try {
      const cleanNote = (note || "").trim();
      const res = await cb.rpc.resolveApproval({
        task_id: task.task_id,
        approval_id: approval.approval_id,
        decision,
        steer_note: decision === "rework" ? cleanNote : null,
        ...(decision === "approve" && reviewBypassed ? { confirm_skip_review: true } : {}),
      });
      const settled = res.ok === true && !res.error;
      if (!settled) {
        state.feedback = { tone: "danger", text: `提交失败：${res.error || "未知错误"}` };
        if (decision !== "approve") return;
      } else {
        const outcome = APPROVAL_STEPS[decision].outcome;
        state.reworkOpen = false;
        state.steerDraft = "";
        state.submittingPhase = "settled";
        state.settledFeedback = { tone: decision === "reject" ? "warn" : "ok", text: outcome };
        cb.onRerender();
        let notified = false;
        if ((decision === "approve" ? state.notifyAfterMerge : state.notifyAfterIntervention) && cb.host.canMessage()) {
          const taskLabel = `任务 ${task.task_id}（${task.label}）`;
          const chatMsg = {
            approve: `已批准并合并${taskLabel}，请继续后续步骤。`,
            rework: `已将${taskLabel}打回返工（指引：${cleanNote.slice(0, 120)}），请使用 wait_cli_task 跟进新轮次。`,
            reject: `已否定并丢弃${taskLabel}的工作树变更，请确认下一步方案。`,
            continue_review: `已放行${taskLabel}，请使用 wait_cli_task 跟进后台验证与 AI Reviewer 审查。`,
          }[decision];
          try {
            notified = await cb.host.sendConversationMessage(`[Ajia Harness] ${chatMsg}`);
          } catch {
            notified = false;
          }
        }
        state.feedback = {
          tone: "ok",
          text: outcome + (notified ? " 已通知主对话继续。" : ""),
        };
      }
      clearSubmission();
      state.animateResolved = settled;
      await cb.onRefresh(true);
      refreshed = true;
    } catch (err) {
      state.feedback = { tone: "danger", text: `调用异常：${String(err)}` };
    } finally {
      if (!refreshed) {
        clearSubmission();
        cb.onRerender();
      }
    }
  };

  if (mergeError) {
    const failure = spot.appendChild(el("div", "alert danger merge-failure"));
    failure.setAttribute("role", "alert");
    failure.appendChild(el("strong", "", "合入失败"));
    failure.appendChild(el("pre", "raw-pre", mergeError));
    const button = failure.appendChild(decisionButton("rework", "btn", "带失败原因打回返工", icons.rotateCcw));
    button.addEventListener("click", () => void submitDecision("rework", `请修复合入失败的原因。\n${mergeError}`));
  }

  const actions = toolbar.appendChild(el("div", "action-row decision-actions"));
  if (reviewBypassed && approval.can_continue_review) {
    const continueBtn = actions.appendChild(decisionButton("continue_review", "btn btn-success", "放行并继续验证/审查", icons.shieldCheck));
    continueBtn.addEventListener("click", () => void submitDecision("continue_review"));
  }
  const approveBtn = decisionButton("approve", reviewBypassed ? "btn btn-warn" : "btn btn-success", reviewBypassed
    ? (skipArmed ? "确认跳过审查直接合并" : "跳过审查直接合并") : "批准并合并", icons.check);
  approveBtn.addEventListener("keydown", (event) => {
    if (reviewBypassed && event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  approveBtn.addEventListener("click", (event) => {
    if (!reviewBypassed || !(event.detail > 1)) void submitDecision("approve");
  });
  actions.appendChild(approveBtn);

  const reworkBtn = iconButton(`btn btn-warn${state.reworkOpen ? " active" : ""}`, state.reworkOpen ? "收起返工指引" : "打回返工", icons.rotateCcw());
  reworkBtn.disabled = state.submitting;
  reworkBtn.setAttribute("aria-expanded", String(state.reworkOpen));
  reworkBtn.addEventListener("click", () => {
    state.reworkOpen = !state.reworkOpen;
    state.rejectArmed = false;
    state.skipReviewApprovalId = null;
    cb.onRerender();
  });
  actions.appendChild(reworkBtn);

  const rejectBtn = decisionButton("reject", `btn btn-danger${state.rejectArmed ? " is-armed" : ""}`,
    state.rejectArmed ? "确认否定并丢弃" : "否定并丢弃", icons.x);
  rejectBtn.addEventListener("click", () => void submitDecision("reject"));
  actions.appendChild(rejectBtn);

  if (cb.host.canMessage()) {
    actions.appendChild(renderNotifyToggle(state, state.reworkOpen || state.rejectArmed));
  }

  if (state.reworkOpen) {
    const drawer = spot.appendChild(el("div", "rework-drawer"));
    const label = drawer.appendChild(el("label", "label", "返工指引"));
    label.htmlFor = "brief-steer-draft";
    const textarea = el("textarea", "textarea");
    textarea.id = label.htmlFor;
    textarea.rows = 3;
    textarea.placeholder = "输入返工指引，CLI Worker 将在原工作树继续修改...";
    textarea.value = state.steerDraft;
    textarea.disabled = state.submitting;
    textarea.addEventListener("input", () => {
      state.steerDraft = textarea.value;
    });
    drawer.appendChild(textarea);

    const quickRow = drawer.appendChild(el("div", "chip-row"));
    for (const preset of QUICK_STEERS) {
      const qBtn = el("button", "chip-btn", preset);
      qBtn.type = "button";
      qBtn.disabled = state.submitting;
      qBtn.addEventListener("click", () => {
        state.steerDraft = state.steerDraft ? `${state.steerDraft}\n${preset}` : preset;
        cb.onRerender();
      });
      quickRow.appendChild(qBtn);
    }

    const rwActions = drawer.appendChild(el("div", "action-row"));
    const sendRw = decisionButton("rework", "btn btn-warn", "发送返工指令", icons.rotateCcw, true);
    sendRw.addEventListener("click", () => void submitDecision("rework", state.steerDraft, true));
    rwActions.appendChild(sendRw);
  }
}

function renderApprovalStamp(
  task: TaskRecord & { finished_at?: number | null }, active: TaskRound, approval: ApprovalRecord,
  status: string, animate: boolean
) {
  const autoApproved = status === "approved" &&
    (active.ai_review?.decision === "auto_approved" || task.ai_review?.decision === "auto_approved");
  const { label, subtitle, tone } = autoApproved
    ? { label: "自动批准", subtitle: "AUTO PASS", tone: "ok" }
    : APPROVAL_STAMP_VERDICTS.get(status) ?? {
      label: Object.hasOwn(DECISION_LABELS, status) ? DECISION_LABELS[status] : status,
      subtitle: status.toUpperCase().slice(0, 10),
      tone: "muted",
    };
  const verdict = `审批结论：${label}`;
  const fullTime = formatFullDateTime(approval.resolved_at ?? active.finished_at ?? task.finished_at);
  const stamp = el("span", `approval-stamp tone-${tone}${animate ? " is-stamping" : ""}`);
  stamp.setAttribute("role", "img");
  stamp.setAttribute("aria-label", verdict);
  stamp.title = [verdict, fullTime, approval.resolution_source].filter(Boolean).join(" · ");

  function appendSvg<K extends keyof SVGElementTagNameMap>(parent: Node, tag: K, attributes: Record<string, string>) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    return parent.appendChild(node);
  }

  const svg = appendSvg(stamp, "svg", { viewBox: "0 0 88 88", width: "90", height: "90", "aria-hidden": "true" });
  const defs = appendSvg(svg, "defs", {});
  const filterId = "approval-stamp-ink";
  const filter = appendSvg(defs, "filter", { id: filterId });
  appendSvg(filter, "feTurbulence", { type: "fractalNoise", baseFrequency: "0.55", numOctaves: "2", result: "grain" });
  appendSvg(filter, "feDisplacementMap", {
    in: "SourceGraphic", in2: "grain", scale: "0.85", xChannelSelector: "R", yChannelSelector: "G",
  });
  const ink = appendSvg(svg, "g", { filter: `url(#${filterId})` });
  const rings = appendSvg(ink, "g", { fill: "none", stroke: "currentColor" });
  appendSvg(rings, "circle", { cx: "44", cy: "44", r: "40", "stroke-width": "2.4" });
  appendSvg(rings, "circle", {
    cx: "44", cy: "44", r: "35.5", "stroke-width": "1", "stroke-dasharray": "2.2 2.2", opacity: "0.72",
  });
  appendSvg(rings, "path", { d: "M12 33h64M12 55h64", "stroke-width": "1.2", opacity: "0.82" });

  const text = appendSvg(ink, "g", { fill: "currentColor", "text-anchor": "middle" });
  appendSvg(text, "text", { class: "approval-stamp-subtitle", x: "44", y: "25.5" }).textContent = subtitle;
  const verdictText = appendSvg(text, "text", { class: "approval-stamp-verdict", x: "44", y: "49" });
  verdictText.textContent = label;
  if (label.length > 5) {
    verdictText.setAttribute("textLength", "60");
    verdictText.setAttribute("lengthAdjust", "spacingAndGlyphs");
  }
  // Drop the year and seconds to fit the date inside the inner ring.
  appendSvg(text, "text", { class: "approval-stamp-time", x: "44", y: "67.5" }).textContent =
    fullTime.slice(-14, -3) || "★ ★ ★";
  return { stamp, label, tone };
}

function renderFailedTask(root: HTMLElement, task: TaskRecord, state: BriefViewState, cb: BriefCallbacks): void {
  const errCard = root.appendChild(el("section", "card spotlight tone-danger"));
  const errorLabel = TASK_ERROR_LABELS.get(task.error?.trim() ?? "");
  errCard.appendChild(el("div", "alert danger", errorLabel || task.error || `任务状态：${taskStatusLabel(task.status)}`));
  renderRecoveryActions(errCard, task, state, cb);
}

function renderRecoveryActions(root: HTMLElement, task: TaskRecord, state: BriefViewState, cb: BriefCallbacks): void {
  if (task.kind !== "cli_exec") return;
  const actions = root.appendChild(el("div", "action-row"));
  const retryBtn = iconButton("btn btn-sm", "重新执行", icons.rotateCcw());
  retryBtn.disabled = state.submitting;
  retryBtn.addEventListener("click", async () => {
    const res = await cb.rpc.retryTask(task.task_id);
    state.feedback = res.error
      ? { tone: "danger", text: res.error }
      : { tone: "ok", text: "已重新排队执行。" };
    await cb.onRefresh();
  });
  actions.appendChild(retryBtn);
  if (task.worktree_path || task.thread_id) {
    const resumeBtn = iconButton("btn btn-sm", "继续执行", icons.play());
    resumeBtn.disabled = state.submitting;
    resumeBtn.addEventListener("click", async () => {
      const res = await cb.rpc.resumeTask(task.task_id);
      state.feedback = res.error
        ? { tone: "danger", text: res.error }
        : { tone: "ok", text: "已在原工作树恢复执行。" };
      await cb.onRefresh();
    });
    actions.appendChild(resumeBtn);
  }
}

function renderActivityTab(
  panel: HTMLElement, task: TaskRecord, isLive: boolean, state: BriefViewState, cb: BriefCallbacks
): void {
  panel.classList.add("brief-activity-tab");
  if (task.live_activity?.recent?.length) panel.appendChild(renderLiveActivity(task, isLive));
  const tabBody = panel.appendChild(el("section", "card brief-activity-card"));
  const spec = task.cli_spec ?? {};
  const contract = [
    ["repo", spec.repo_root],
    ["branch", task.worktree_branch],
    ["allowed", spec.allowed_paths],
    ["forbidden", spec.forbidden_paths],
  ] as const;
  const contractFields = contract.filter(([, value]) => value);
  if (contractFields.length) {
    const section = tabBody.appendChild(el("section", "workspace-contract"));
    section.appendChild(el("h2", "brief-section-title", "工作区契约"));
    const fields = section.appendChild(el("dl", "brief-contract mono"));
    for (const [name, value] of contractFields) {
      fields.appendChild(el("dt", "muted", name));
      if (Array.isArray(value)) {
        const paths = fields.appendChild(el("dd", "contract-paths"));
        const tone = name === "forbidden" && value.length ? " is-forbidden" : "";
        for (const path of value.length ? value : ["[]"]) {
          paths.appendChild(el("span", `contract-path-chip mono${tone}`, path));
        }
      } else {
        fields.appendChild(el("dd", "", value));
      }
    }
  }

  if (task.steering_messages?.length) {
    const steerSec = tabBody.appendChild(el("div", "brief-section"));
    steerSec.appendChild(el("h2", "brief-section-title", `历史返工指引（${task.steering_messages.length} 次）`));
    const ul = steerSec.appendChild(el("ul", "event-list"));
    for (const s of task.steering_messages) {
      ul.appendChild(el("li", "", `#${s.seq ?? ""} ${s.instruction || ""}`));
    }
  }

  const evHead = tabBody.appendChild(el("div", "row-between brief-section"));
  const events = task.events || [];
  const filtered = state.showRawEvents ? events : events.filter((e) => !isRawEvent(e));
  evHead.appendChild(
    el("h2", "brief-section-title", `任务事件流（显示 ${filtered.length} / 总计 ${task.events_total ?? events.length}）`)
  );
  const rawToggle = el("button", "btn btn-sm", state.showRawEvents ? "隐藏原始流事件" : "显示原始流事件");
  rawToggle.type = "button";
  rawToggle.addEventListener("click", () => {
    state.showRawEvents = !state.showRawEvents;
    cb.onRerender();
  });
  evHead.appendChild(rawToggle);

  const list = tabBody.appendChild(el("ul", "event-list"));
  if (!filtered.length) {
    list.appendChild(el("li", "muted", "暂无事件记录。"));
  } else {
    for (const ev of [...filtered].reverse()) {
      const li = list.appendChild(el("li", "event-item"));
      const time = li.appendChild(el("time", "mono muted", formatTime24(ev.timestamp)));
      const fullTime = formatFullDateTime(ev.timestamp);
      if (fullTime) time.title = fullTime;
      const type = ev.event_type || "event";
      li.appendChild(el("span", `pill mono ${TASK_EVENT_TONES.get(type) ?? "muted"}`, type));
      li.appendChild(el("span", "", ev.message || ""));
    }
  }
}

function showBriefTab(state: BriefViewState, key: BriefViewState["activeTab"], rerender: () => void): void {
  const wasScrolled = window.scrollY > 0;
  state.activeTab = key;
  rerender();
  const tab = document.getElementById(`brief-tab-${key}`);
  tab?.focus({ preventScroll: true });
  const tabs = tab?.parentElement;
  const panel = document.getElementById("brief-panel");
  if (wasScrolled && tabs && panel) {
    const delta = panel.getBoundingClientRect().top - tabs.offsetHeight;
    // Keep the beginning of the new panel below the sticky tab bar without jumping downward.
    if (delta < 0) window.scrollBy({ top: delta, behavior: "instant" });
  }
}

function renderPrTabs(
  tabs: HTMLElement, state: BriefViewState, fileCount: number, activityCount: number,
  rerender: () => void
): void {
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "任务详情");
  const items = [
    { key: "overview", label: "概览", icon: icons.fileText },
    { key: "diff", label: "代码变更", icon: icons.code, count: fileCount },
    { key: "activity", label: "活动轨迹", icon: icons.activity, count: activityCount },
  ] as const;
  const activate = (key: BriefViewState["activeTab"]) => {
    if (state.activeTab !== key) showBriefTab(state, key, rerender);
  };
  for (const [index, { key, label, icon, ...badge }] of items.entries()) {
    const selected = state.activeTab === key;
    const tab = tabs.appendChild(iconButton("pr-tab", label, icon()));
    tab.id = `brief-tab-${key}`;
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(selected));
    tab.setAttribute("aria-controls", "brief-panel");
    tab.tabIndex = selected ? 0 : -1;
    if ("count" in badge) tab.appendChild(el("span", "count-badge", badge.count));
    tab.addEventListener("click", () => activate(key));
    tab.addEventListener("keydown", (event) => {
      const last = items.length - 1;
      const next = { ArrowLeft: (index + last) % items.length, ArrowRight: (index + 1) % items.length, Home: 0, End: last };
      if (!Object.hasOwn(next, event.key)) return;
      event.preventDefault();
      activate(items[next[event.key as keyof typeof next]].key);
    });
  }
}

function renderChangedFiles(
  container: HTMLElement, files: string[], statText: string, onDiff: (file: string) => void, onOpenFile: FileClickHandler
): void {
  if (!files.length) return;
  const stat = parseDiffStat(statText, files);
  const stats = new Map(stat?.entries.map((entry) => [entry.path, entry]));
  const section = container.appendChild(el("section", "brief-section"));
  section.appendChild(el("h3", "brief-section-title", `变更文件 · ${files.length}`));
  const list = section.appendChild(el("ul", "brief-file-list"));
  if (stat) list.setAttribute("style", `--diff-stat-number-width: ${stat.numberWidth}ch`);
  for (const path of files) {
    const row = list.appendChild(el("li", "brief-file-row"));
    const diff = row.appendChild(iconButton("brief-file-link mono", path, icons.fileText()));
    diff.title = `查看 ${path} 的 Diff`;
    diff.addEventListener("click", () => onDiff(path));
    row.addEventListener("click", (event) => {
      if (event.target === row) onDiff(path);
    });

    const entry = stats.get(path);
    if (entry) {
      const values = row.appendChild(renderDiffStatValues(entry, true));
      values.addEventListener("click", () => onDiff(path));
    }

    const open = row.appendChild(el("button", "btn btn-xs brief-file-open"));
    open.type = "button";
    open.title = `在侧边栏打开源码：${path}`;
    open.setAttribute("aria-label", open.title);
    open.appendChild(icons.externalLink());
    open.addEventListener("click", () => void onOpenFile(path));
  }
}

export function renderBriefView(
  root: HTMLElement,
  state: BriefViewState,
  cb: BriefCallbacks
): void {
  const focused = document.activeElement;
  const focusedTab = focused?.classList.contains("pr-tab") ? focused.id : null;
  const focusedDiffControl = focused?.closest(".diff-mode-tabs, .diff-stat-list") ? focused.id : null;
  root.replaceChildren();
  const payload = state.payload;

  const header = root.appendChild(el("header", "top-bar brief-header"));
  const headerLeft = header.appendChild(el("div", "top-bar-left"));
  const backBtn = headerLeft.appendChild(iconButton(
    "btn btn-sm dashboard-action brief-back-btn", state.inlineMode ? "控制塔" : "返回控制塔", icons.chevronLeft()
  ));
  backBtn.addEventListener("click", cb.onBackToDashboard);

  if (!payload || payload.daemon_conflict || payload.error || !payload.task) {
    headerLeft.appendChild(el("h1", "top-title title", state.taskId ? `任务 ${state.taskId}` : "任务简报"));
    const alert = root.appendChild(el("div", "alert danger"));
    if (payload?.daemon_conflict) {
      alert.setAttribute("role", "alert");
      const message = alert.appendChild(el("div"));
      message.appendChild(el("strong", "", "Mode B 守护进程版本或目录冲突"));
      if (payload.error) message.appendChild(el("p", "", payload.error));
      message.appendChild(el("p", "", "请停止并重启守护进程，然后重新打开任务简报。"));
      message.appendChild(el("pre", "raw-pre", "python3 ctl.py daemon-stop\npython3 ctl.py daemon-start"));
    } else {
      alert.textContent =
        payload?.daemon_unreachable
          ? `无法连接 Mode B 守护进程（${payload.daemon_url || "http://127.0.0.1:18923"}）。请确认已启动 daemon。`
          : `加载任务简报失败：${payload?.error || "任务不存在"}`;
    }
    return;
  }

  const task: TaskRecord & { last_event_seq?: number } = payload.task;
  if (state.rollbackRequest && (state.rollbackRequest.task_id !== task.task_id ||
      state.rollbackRequest.expected_event_seq !== task.last_event_seq)) {
    state.rollbackRequest = null;
    state.rollbackAction = null;
  }
  const approval = payload.approval ?? task.approval ?? null;
  const isPending = Boolean(approval && approval.is_pending);
  const resolvedStatus = approval?.status && !isPending ? visibleApprovalStatus(approval) : null;
  const animateResolved = state.animateResolved;
  const tone = statusTone(task.status);
  const isLive = task.status === "running" || task.status === "queued";
  const spec = task.cli_spec || {};
  const round = resolveRound(task, approval, state.selectedRound);
  const { rounds, active, current, isCurrent, hasOtherRounds } = round;
  const currentNum = current.round;
  const repoRoot = spec.repo_root || null;
  const roundFiles = active.changed_files ?? (isCurrent ? approval?.changed_files : undefined);
  const statText = (active.diff_stat ?? (isCurrent ? approval?.diff_stat : ""))?.trim() ?? "";
  const tabs = !state.inlineMode ? root.appendChild(el("div", "pr-tabs")) : null;

  const setNotice = (tone: "ok" | "warn" | "danger", text: string) => {
    state.feedback = { tone, text };
    cb.onRerender();
  };

  const handleOpenFile: FileClickHandler = async (target: string) => {
    const res = await cb.host.openWorkspaceFile(target, repoRoot);
    if (res.outcome === "opened") {
      setNotice("ok", `已在侧边栏打开：${res.displayPath}`);
    } else if (res.outcome === "copied") {
      setNotice("warn", `当前视图无侧边栏，已复制路径：${res.displayPath}`);
    } else {
      setNotice("warn", `无法在当前视图打开：${res.displayPath}`);
    }
  };

  const diffScope = JSON.stringify([task.task_id, active.round, isCurrent, isCurrent ? approval?.approval_id : active.snapshot,
    isCurrent ? [task.status, active.snapshot] : active.checkpoint_ref, roundFiles]);
  if (state.diffState?.scope !== diffScope) {
    const previous = state.diffState;
    const next = createLazyDiffState(task.task_id, roundFiles ?? [], diffScope, isCurrent ? undefined : active.round);
    if (previous) {
      next.viewMode = previous.viewMode;
      if (previous.selectedFile ? next.changedFiles.includes(previous.selectedFile) : previous.changedFiles.length > 0) {
        next.selectedFile = previous.selectedFile;
      }
    }
    state.diffState = next;
  }
  const diffState = state.diffState;
  const files = roundFiles ?? diffState.changedFiles;

  const headerRight = header.appendChild(el("div", "top-bar-right"));
  const titleWrap = header.appendChild(el("div", "title-wrap"));
  const titleRow = titleWrap.appendChild(el("div", "brief-title-row"));
  const title = task.label || task.task_id;
  const commit = icons.parseCommitTitle(title);
  if (commit) {
    const badge = titleRow.appendChild(el("span", `ctype ${commit.type}`, commit.type));
    badge.setAttribute("aria-hidden", "true");
    if (commit.scope) badge.title = `${commit.type}(${commit.scope})`;
  }
  const heading = titleRow.appendChild(el("h1", "top-title title", commit?.subject ?? title));
  heading.title = title;
  const subPills = titleWrap.appendChild(el("div", "pill-row brief-meta"));
  const statusPill = subPills.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskStatusLabel(task.status)));
  const copyId = subPills.appendChild(el("button", "pill mono muted brief-copy-id", task.task_id));
  copyId.type = "button";
  copyId.title = "点击复制任务 ID";
  copyId.setAttribute("aria-label", `复制任务 ID：${task.task_id}`);
  copyId.appendChild(icons.copy());
  copyId.addEventListener("click", async () => {
    try {
      const copy = navigator.clipboard?.writeText?.(task.task_id);
      if (!copy) {
        setNotice("warn", "当前环境不支持剪贴板，请手动复制任务 ID。");
        return;
      }
      await copy;
      setNotice("ok", `已复制任务 ID：${task.task_id}`);
    } catch {
      setNotice("warn", "复制失败，请手动复制任务 ID。");
    }
  });
  const agentTag = [spec.role, spec.model || spec.agent, spec.effort].filter(Boolean).join(" · ");
  if (agentTag) subPills.appendChild(el("span", "pill muted brief-role-meta", agentTag));
  if (spec.role !== "reviewer") {
    const hasReviewerModel = (review?: AiReview | null) => Boolean(review?.reviewer_model || review?.model);
    const review = [active.ai_review, task.ai_review].find(hasReviewerModel)
      || rounds.findLast((r) => hasReviewerModel(r.ai_review))?.ai_review
      || active.ai_review || task.ai_review;
    const reviewerModel = review?.reviewer_model || review?.model;
    // Policy can issue a decision before the reviewer runs.
    const reviewerRan = review?.verdict || review?.summary || (review?.decision &&
      (review === active.ai_review || isCurrent) && active.stage_finished_at?.reviewer != null);
    if (reviewerModel || reviewerRan) {
      const role = spec.review_policy?.reviewer_role;
      const reviewerRole = (typeof role === "string" && role.trim()) || "reviewer";
      const reviewerEffort = review?.reviewer_effort || review?.effort;
      const reviewerTag = [reviewerRole, reviewerModel, reviewerEffort].filter(Boolean).join(" · ");
      subPills.appendChild(el("span", "pill muted brief-role-meta", reviewerTag));
    }
  }
  if (task.rework_count) subPills.appendChild(el("span", "pill warn", `返工 #${task.rework_count}`));
  if (approval && resolvedStatus !== null) {
    titleWrap.classList.add("has-approval-stamp");
    const { stamp } = renderApprovalStamp(task, current, approval, resolvedStatus, animateResolved);
    titleWrap.appendChild(stamp);
    statusPill.title = stamp.title;
  }
  state.animateResolved = false;

  if (state.inlineMode) {
    const expandBtn = el("button", "btn btn-sm", "展开完整简报");
    expandBtn.type = "button";
    expandBtn.addEventListener("click", () => {
      state.inlineMode = false;
      cb.onRerender();
    });
    headerRight.appendChild(expandBtn);
  }
  const refreshBtn = el("button", "btn btn-sm dashboard-action refresh-action");
  refreshBtn.type = "button";
  refreshBtn.title = "刷新";
  refreshBtn.setAttribute("aria-label", "刷新");
  refreshBtn.appendChild(icons.refresh());
  refreshBtn.addEventListener("click", () => void cb.onRefresh());
  if (isLive && cb.host.canMessage()) {
    const watch = el("button", "btn btn-sm", cb.watching ? "停止后台等待" : "后台等待");
    watch.type = "button";
    watch.title = "保持控制塔打开，任务待审批或结束时通知主对话";
    watch.setAttribute("aria-pressed", String(cb.watching));
    watch.addEventListener("click", cb.onToggleWatch);
    headerRight.appendChild(watch);
  }
  headerRight.appendChild(refreshBtn);

  // Active model context attachment banner
  const attachedLabel = cb.host.getAttachedLabel();
  if (attachedLabel && cb.host.canUpdateContext()) {
    const ctxBanner = root.appendChild(el("div", "alert info row-between"));
    ctxBanner.appendChild(el("span", "", `已附带到下一条消息：${attachedLabel}`));
    const clearCtxBtn = el("button", "btn btn-xs", "清除上下文");
    clearCtxBtn.type = "button";
    clearCtxBtn.addEventListener("click", async () => {
      await cb.host.clearModelContext();
      cb.onRerender();
    });
    ctxBanner.appendChild(clearCtxBtn);
  }

  const panel = root.appendChild(el("div", "brief-panel"));
  if (tabs) {
    const activityCount = (task.live_activity?.recent?.length ?? 0) + (task.events_total ?? task.events?.length ?? 0);
    renderPrTabs(tabs, state, files.length, activityCount, cb.onRerender);
    panel.id = "brief-panel";
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", `brief-tab-${state.activeTab}`);
    panel.tabIndex = 0;
    if (focusedTab) document.getElementById(focusedTab)?.focus({ preventScroll: true });
  }
  renderFeedback(root, state, refreshBtn);

  if (tabs && state.activeTab === "activity") {
    renderActivityTab(panel, task, isLive, state, cb);
    return;
  }
  if (tabs && state.activeTab === "diff") {
    if (hasOtherRounds) panel.appendChild(el("h2", "brief-section-title", `R${active.round} · 代码变更`));
    if (statText) {
      const stat = panel.appendChild(el("details", "diff-stat"));
      stat.open = state.diffStatOpen;
      let lastOpen = stat.open;
      stat.addEventListener("toggle", () => {
        if (stat.open === lastOpen) return;
        state.diffStatOpen = lastOpen = stat.open;
      });
      const label = stat.appendChild(el("summary", "icon-label"));
      label.append(icons.chevronDown(), document.createTextNode("变更统计"));
      const totals = renderDiffStatSummary(statText);
      if (totals) label.appendChild(totals);
      stat.appendChild(renderDiffStatBody(statText, (file) => {
        state.diffStatOpen = stat.open;
        diffState.selectedFile = file;
        cb.onRerender();
      }, files));
    }
    renderLazyDiffPanel(panel.appendChild(el("div", "diff-panel")), diffState, files, cb.rpc, cb.onRerender, {
      host: cb.host, onOpenFile: handleOpenFile, onNotice: setNotice,
    });
    if (focusedDiffControl) document.getElementById(focusedDiffControl)?.focus({ preventScroll: true });
    return;
  }

  let recoveryMessage: string | undefined;
  if (approval && isPending) {
    renderPendingApproval(panel, task, approval, active.ai_review, state, cb);
  } else if (approval && resolvedStatus !== null) {
    const reason = resolveExplicitEscalationReason(task, approval, active.ai_review);
    const error = task.error?.trim();
    if (task.status === "cancelled" && ((resolvedStatus === "rejected" && error === "approval_rejected") ||
        (resolvedStatus === "expired" && error === "approval_expired"))) {
      recoveryMessage = TASK_ERROR_LABELS.get(error);
    }
    if (reason || recoveryMessage) {
      const strip = panel.appendChild(el("div", `approval-resolved-strip${animateResolved ? " is-entering" : ""}`));
      if (reason) strip.appendChild(el("span", "approval-evidence", `升级人工原因：${reason}`));
      if (recoveryMessage) {
        strip.appendChild(el("span", "", recoveryMessage));
        renderRecoveryActions(strip, task, state, cb);
      }
    }
  }
  if (!recoveryMessage && (task.status === "failed" || task.status === "cancelled")) {
    renderFailedTask(panel, task, state, cb);
  }
  if (isLive) panel.appendChild(renderLiveActivity(task, true));

  const summaryCard = panel.appendChild(el("section", "card brief-overview"));
  const sumTop = summaryCard.appendChild(el("div", "row-between brief-overview-head"));
  sumTop.appendChild(el("h2", "card-title", "执行概览"));
  if (hasOtherRounds) {
    const switcher = sumTop.appendChild(el("div", "pill-row brief-rounds"));
    switcher.setAttribute("role", "group");
    switcher.setAttribute("aria-label", "执行轮次");
    const roundNumbers = [...new Set([...rounds.map((r) => r.round), currentNum])].sort((a, b) => a - b);
    for (const number of roundNumbers) {
      const isCurrentRound = number === currentNum;
      const key = isCurrentRound ? "latest" : number;
      const selected = number === active.round;
      const btn = el("button", `chip-btn${selected ? " active" : ""}`, `R${number}${isCurrentRound ? " " : ""}`);
      if (isCurrentRound) {
        btn.appendChild(el("span", "brief-round-current", "· 当前"));
        btn.setAttribute("aria-label", `R${number}，当前轮次`);
        btn.title = "跟随当前轮次";
      }
      btn.type = "button";
      btn.disabled = state.submitting;
      btn.setAttribute("aria-pressed", String(selected));
      btn.addEventListener("click", () => {
        if (state.selectedRound !== key) state.rollbackRequest = null;
        state.selectedRound = key;
        state.rollbackAction = null;
        state.rollbackDraft = "";
        cb.onRerender();
      });
      switcher.appendChild(btn);
    }
  }
  const roundLedger = renderUsageLedger(active.usage, active.duration_sec);
  if (roundLedger) sumTop.appendChild(roundLedger);

  if (active.checkpoint_ref && task.worktree_path && task.worktree_exists &&
      ["waiting_for_approval", "failed", "cancelled"].includes(task.status) &&
      (!isCurrent || task.status !== "waiting_for_approval")) {
    summaryCard.appendChild(renderRollbackActions(task, active.round, isPending, state, cb));
  }
  const flow = summaryCard.appendChild(el("div", "brief-section brief-flow"));
  flow.appendChild(renderPipeline(task, approval, round));
  if (isCurrent && isLive && task.kind !== "cli_exec") {
    flow.appendChild(renderTaskProgress(task.status, task.progress));
  }

  const conclusion = summaryCard.appendChild(el("div", "brief-section brief-conclusion"));
  renderRichSummary(
    conclusion.appendChild(el("div", "rich-text")),
    active.coder_summary || (isCurrent && !approval?.checkpoint_round && task.status !== "queued" && task.final_message) ||
      (isCurrent && task.status === "running" ? "正在执行中..." : "暂无输出总结。"),
    handleOpenFile
  );

  const openDiff = (file?: string) => {
    if (file) diffState.selectedFile = file;
    state.inlineMode = false;
    showBriefTab(state, "diff", cb.onRerender);
  };
  renderChangedFiles(summaryCard, files, statText, openDiff, handleOpenFile);

  const checkScope = `${task.task_id}:${state.selectedRound}:${active.round}`;
  if (state.checkScope !== checkScope) {
    state.checkScope = checkScope;
    state.checkOpen = {};
  }
  renderChecksCard(summaryCard, task.task_id, active, state.checkOpen, cb.host, handleOpenFile, setNotice);

  if (state.inlineMode) {
    if (files.length || approval?.has_diff || payload.has_diff) {
      const footer = panel.appendChild(el("div", "inline-footer"));
      const label = files.length ? `展开代码 Diff（${files.length} 文件）` : "展开代码 Diff";
      const button = footer.appendChild(iconButton("btn btn-sm", label, icons.code()));
      button.addEventListener("click", () => openDiff());
    }
    return;
  }

  renderGoal(panel, spec.prompt, state, handleOpenFile);
}
