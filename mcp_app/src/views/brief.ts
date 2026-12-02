import type { HostBridge } from "../host";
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
import { createLazyDiffState, renderLazyDiffPanel, type LazyDiffState } from "./diff";
import {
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

const VERDICT_LABELS: Record<string, string> = {
  approve: "建议批准",
  rework: "建议返工",
  escalate: "建议升级人工",
  reject: "建议拒绝",
};

const DECISION_LABELS: Record<string, string> = {
  auto_approved: "AI 自动批准",
  auto_rework: "自动返工",
  escalated: "升级人工定夺",
  pending: "待定夺",
  approved: "已批准",
  rejected: "已否定",
  rework: "已转返工",
  continued: "已放行审查",
  expired: "已过期",
};

function visibleApprovalStatus(approval: ApprovalRecord): string {
  return approval.is_pending === false && approval.status === "pending" ? "expired" : approval.status;
}

export interface BriefViewState {
  taskId: string;
  payload: BriefPayload | null;
  inlineMode: boolean;
  goalExpanded: boolean;
  activeTab: "timeline" | "stat" | "diff";
  selectedRound: "latest" | number;
  checkScope: string;
  checkOpen: Record<string, boolean>;
  showRawEvents: boolean;
  reworkOpen: boolean;
  steerDraft: string;
  notifyConversation: boolean;
  rejectArmed: boolean;
  skipReviewApprovalId: string | null;
  rollbackAction: "rework" | "prepare_approval" | null;
  rollbackDraft: string;
  rollbackRequest: RollbackRoundParams | null;
  submitting: boolean;
  feedback: { tone: "ok" | "danger" | "warn"; text: string } | null;
  diffState: LazyDiffState | null;
}

export function createBriefViewState(
  taskId: string,
  payload: BriefPayload | null,
  inlineMode: boolean
): BriefViewState {
  const changed = payload?.approval?.changed_files || payload?.task?.approval?.changed_files || [];
  return {
    taskId,
    payload,
    inlineMode,
    goalExpanded: false,
    activeTab: "timeline",
    selectedRound: "latest",
    checkScope: "",
    checkOpen: {},
    showRawEvents: false,
    reworkOpen: false,
    steerDraft: "",
    notifyConversation: true,
    rejectArmed: false,
    skipReviewApprovalId: null,
    rollbackAction: null,
    rollbackDraft: "",
    rollbackRequest: null,
    submitting: false,
    feedback: null,
    diffState: createLazyDiffState(taskId, changed),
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
  const toggle = card.appendChild(el("button", "btn btn-sm goal-toggle"));
  toggle.type = "button";
  toggle.setAttribute("aria-controls", body.id);
  const preview = summarizePrompt(prompt);
  const update = () => {
    renderRichSummary(body, state.goalExpanded ? full : preview, onFileClick);
    toggle.textContent = state.goalExpanded ? "收起目标" : "展开完整目标";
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
  return { rounds, active, isCurrent: active.round === currentNum, hasOtherRounds: rounds.some((r) => r.round !== currentNum) };
}

type PipelineState = "done" | "current" | "warn" | "stopped" | "idle";
const PIPELINE_ICONS: Record<PipelineState, string> = {
  done: "✓",
  warn: "!",
  current: "●",
  stopped: "✕",
  idle: "○",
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

function renderLiveActivity(task: TaskRecord, isLive: boolean): HTMLElement {
  const activity = task.live_activity;
  const recent = activity?.recent || [];
  const card = el("section", "card live-activity");
  const top = card.appendChild(el("div", "row-between"));
  top.appendChild(el("h2", "card-title", "实时活动流"));
  const status = top.appendChild(el("div", "pill-row"));
  const tone = statusTone(task.status);
  status.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskPhaseLabel(task)));
  const clock = isLive ? renderPhaseClock(activity?.phase_started_at) : null;
  if (clock) status.appendChild(clock);

  const action = activity?.current_action || (!isLive ? recent.at(-1)?.summary : null);
  if (action) card.appendChild(el("p", "live-action", action));
  if (!recent.length) {
    card.appendChild(el("p", "live-action muted", "等待活动上报"));
    return card;
  }
  const list = card.appendChild(el("ol", "live-event-list"));
  list.setAttribute("aria-label", "最近活动，最新在前");
  for (const item of [...recent].sort((a, b) => b.seq - a.seq)) {
    const kind = Object.hasOwn(ACTIVITY_LABELS, item.kind) ? item.kind : null;
    const label = kind ? ACTIVITY_LABELS[kind] : "活动";
    const source = Object.hasOwn(ACTIVITY_SOURCES, item.source) ? ACTIVITY_SOURCES[item.source] : item.source;
    const row = list.appendChild(el("li", "live-event"));
    const rail = row.appendChild(el("span", "live-event-rail"));
    const icon = rail.appendChild(el("span", `live-event-icon kind-${item.kind}`));
    icon.title = `${label} · ${source}`;
    icon.setAttribute("role", "img");
    icon.setAttribute("aria-label", label);
    icon.appendChild(renderActivityIcon(kind ?? "tool"));

    const detail = row.appendChild(el("span", "live-event-detail"));
    detail.appendChild(el("span", `live-event-source${item.source === "reviewer" ? " is-reviewer" : ""}`, source));
    const summary = detail.appendChild(el("span", `live-event-summary${kind === "command" ? " mono is-command" : ""}`, item.summary));
    if (item.target) summary.title = item.target;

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
    item.appendChild(el("span", "pipeline-icon", PIPELINE_ICONS[state])).setAttribute("aria-hidden", "true");
    const text = item.appendChild(el("span", "pipeline-text"));
    text.appendChild(el("strong", "", label));
    text.appendChild(el("span", "pipeline-detail mono", shortTime ? `${detail} · ${shortTime}` : detail));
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
  const alert = container.appendChild(el("div", `alert escalation-callout ${manual ? "info is-manual" : "warn"}`));
  if (isPending && !manual) alert.setAttribute("role", "alert");
  alert.appendChild(el("span", "escalation-icon", manual ? "ℹ" : "⚠")).setAttribute("aria-hidden", "true");
  const message = alert.appendChild(el("div"));
  message.appendChild(el("strong", "", reason.label));
  message.appendChild(document.createTextNode(reason.text));
}

type CheckTone = "ok" | "warn" | "danger" | "muted";

const CHECK_ICONS: Record<CheckTone, string> = { ok: "✓", warn: "⚠", danger: "✕", muted: "•" };
const RISK_LABELS: Record<string, string> = { low: "低风险", medium: "中风险", high: "高风险" };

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
  head.appendChild(el("span", `pill check-badge ${tone}`, resultStatus(result)));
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
  const count = [prechecks, preflight, verification, hasReview].filter(Boolean).length;
  if (!count) return;

  const card = container.appendChild(el("section", "checks-card"));
  const header = card.appendChild(el("div", "checks-head"));
  header.appendChild(el("h3", "", `验证与审查清单（${count} 项）`));
  header.appendChild(el("span", "muted small", "点击展开命令输出或附带到主对话"));

  const attachButton = (label: string, getText: () => string) => {
    const button = el("button", "btn btn-xs", "附带");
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
    const row = card.appendChild(el("details", `check-row tone-${options.tone}`));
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
    main.appendChild(el("span", "check-icon", CHECK_ICONS[options.tone])).setAttribute("aria-hidden", "true");
    main.appendChild(el("strong", "check-title", title));
    main.appendChild(el("span", `pill check-badge ${options.tone}`, options.label));
    const meta = summary.appendChild(el("span", "check-meta"));
    const duration = checkDuration(options.duration);
    if (duration && options.duration !== 0) meta.appendChild(el("span", "muted mono", duration));
    if (host.canUpdateContext()) meta.appendChild(attachButton(`${title} (${taskId})`, options.getText));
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
    const body = addRow("commitPreflight", "提交预检 (Commit Preflight)", {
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
    const body = addRow("hostVerification", "宿主机验证 (Host Verification)", {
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
    const body = addRow("aiReview", "AI Reviewer 审查结论", {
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
  rpc: HarnessRpc;
  host: HostBridge;
  onBackToDashboard: () => void;
  onRefresh: () => Promise<void>;
  onRerender: () => void;
}

function renderNotifyToggle(state: BriefViewState): HTMLElement {
  const label = el("label", "checkbox-label");
  const checkbox = el("input");
  checkbox.type = "checkbox";
  checkbox.checked = state.notifyConversation;
  checkbox.addEventListener("change", () => {
    state.notifyConversation = checkbox.checked;
  });
  label.append(checkbox, document.createTextNode("提交后通知主对话继续"));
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
      state.diffState = createLazyDiffState(task.task_id, result.task?.approval?.changed_files || []);
      const outcome = mode === "rework"
        ? `已回退至 R${round} 并排队返工。`
        : `已恢复 R${round} 快照并生成新审批单。`;
      state.feedback = { tone: "ok", text: outcome };
      await cb.onRefresh();
      if (state.notifyConversation && cb.host.canMessage()) {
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
  if (!isPending && cb.host.canMessage()) actions.appendChild(renderNotifyToggle(state));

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

export function renderBriefView(
  root: HTMLElement,
  state: BriefViewState,
  cb: BriefCallbacks
): void {
  root.replaceChildren();
  const payload = state.payload;

  if (!payload || payload.error || !payload.task) {
    const bar = root.appendChild(el("header", "top-bar"));
    const backBtn = el("button", "btn btn-sm", "← 控制塔");
    backBtn.type = "button";
    backBtn.addEventListener("click", cb.onBackToDashboard);
    bar.appendChild(backBtn);
    bar.appendChild(el("h1", "top-title", state.taskId ? `任务 ${state.taskId}` : "任务简报"));
    root.appendChild(
      el(
        "div",
        "alert danger",
        payload?.daemon_unreachable
          ? `无法连接 Mode B 守护进程（${payload.daemon_url || "http://127.0.0.1:18923"}）。请确认已启动 daemon。`
          : `加载任务简报失败：${payload?.error || "任务不存在"}`
      )
    );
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
  const tone = statusTone(task.status);
  const isLive = task.status === "running" || task.status === "queued";
  const spec = task.cli_spec || {};
  const round = resolveRound(task, approval, state.selectedRound);
  const { rounds, active, isCurrent, hasOtherRounds } = round;
  const repoRoot = spec.repo_root || null;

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

  // Ensure lazy diff state matches task & changed files
  const changedFiles = approval?.changed_files || [];
  if (!state.diffState || state.diffState.taskId !== task.task_id) {
    state.diffState = createLazyDiffState(task.task_id, changedFiles);
  } else if (changedFiles.length && !state.diffState.changedFiles.length) {
    state.diffState.changedFiles = [...changedFiles];
    state.diffState.selectedFile = changedFiles[0];
  }

  // Header
  const header = root.appendChild(el("header", "top-bar"));
  const headerLeft = header.appendChild(el("div", "top-bar-left"));
  const backBtn = el("button", "btn btn-sm", state.inlineMode ? "控制塔" : "← 控制塔");
  backBtn.type = "button";
  backBtn.addEventListener("click", cb.onBackToDashboard);
  headerLeft.appendChild(backBtn);

  const mark = headerLeft.appendChild(el("span", `header-mark tone-${tone}`));
  mark.setAttribute("aria-hidden", "true");
  const titleWrap = headerLeft.appendChild(el("div", "title-wrap"));
  titleWrap.appendChild(el("h1", "top-title", task.label || task.task_id));
  const subPills = titleWrap.appendChild(el("div", "pill-row"));
  subPills.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskStatusLabel(task.status)));
  subPills.appendChild(el("span", "pill mono muted", task.task_id));
  const agentTag = [spec.role, spec.model || spec.agent, spec.effort].filter(Boolean).join(" · ");
  if (agentTag) subPills.appendChild(el("span", "pill muted", agentTag));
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
      subPills.appendChild(el("span", "pill muted", reviewerTag));
    }
  }
  if (task.rework_count) subPills.appendChild(el("span", "pill warn", `返工 #${task.rework_count}`));

  const headerRight = header.appendChild(el("div", "top-bar-right"));
  if (state.inlineMode) {
    const expandBtn = el("button", "btn btn-sm", "展开完整简报");
    expandBtn.type = "button";
    expandBtn.addEventListener("click", () => {
      state.inlineMode = false;
      cb.onRerender();
    });
    headerRight.appendChild(expandBtn);
  }
  const refreshBtn = el("button", "btn btn-sm", "刷新");
  refreshBtn.type = "button";
  refreshBtn.addEventListener("click", () => void cb.onRefresh());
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

  // Feedback alert
  if (state.feedback) {
    root.appendChild(el("div", `alert ${state.feedback.tone}`, state.feedback.text));
  }

  // Decision Spotlight (Pending Approval or Resolved Banner)
  if (approval) {
    const approvalStatus = visibleApprovalStatus(approval);
    const reviewBypassed = isPending && approval.review_bypassed === true;
    const mergeError = isPending ? task.merge_error?.trim() : null;
    const skipArmed = state.skipReviewApprovalId === approval.approval_id;
    const approvalTone = isPending ? "warn" : ["approved", "continued"].includes(approvalStatus) ? "ok" : "danger";
    const spot = root.appendChild(el("section", `card spotlight tone-${approvalTone}${isPending ? " is-pending" : ""}`));
    const row = spot.appendChild(el("div", "row-between spotlight-head"));
    const titleGroup = row.appendChild(el("div", "pill-row"));
    titleGroup.appendChild(el("h2", "card-title", isPending ? "待定夺焦点" : "审批记录"));
    titleGroup.appendChild(
      el(
        "span",
        `pill status-pill ${approvalTone}`,
        DECISION_LABELS[approvalStatus] || approvalStatus
      )
    );
    if (isPending && typeof approval.remaining_sec === "number") {
      const cd = el("span", "pill countdown-pill warn", `剩余 ${formatDuration(approval.remaining_sec)}`);
      cd.id = "brief-countdown";
      titleGroup.appendChild(cd);
    }
    if (approval.resolution_source) {
      titleGroup.appendChild(el("span", "pill mono muted", `来源: ${approval.resolution_source}`));
    }
    if (reviewBypassed) {
      const warning = spot.appendChild(el("div", "alert warn review-gate-warning",
        `当前改动因${reviewGateReason(approval)}。`));
      warning.setAttribute("role", "alert");
    }

    const reason = resolveApprovalReason(task, approval, active.ai_review);
    const coveredByWarning = (reviewBypassed || mergeError) && !resolveExplicitEscalationReason(task, approval, active.ai_review);
    if (reason && !coveredByWarning && (isPending || reason.kind === "escalation")) {
      renderApprovalReason(spot, reason, isPending);
    }

    if (isPending) {
      const submitDecision = async (decision: ApprovalDecision, note?: string) => {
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
        state.rejectArmed = false;
        state.skipReviewApprovalId = null;
        state.feedback = null;
        cb.onRerender();
        try {
          const cleanNote = (note || "").trim();
          const res = await cb.rpc.resolveApproval({
            task_id: task.task_id,
            approval_id: approval.approval_id,
            decision,
            steer_note: decision === "rework" ? cleanNote : null,
            ...(decision === "approve" && reviewBypassed ? { confirm_skip_review: true } : {}),
          });
          if (res.error || !res.ok) {
            state.feedback = { tone: "danger", text: `提交失败：${res.error || "未知错误"}` };
            if (decision === "approve") await cb.onRefresh();
          } else {
            const msgMap = {
              approve: "已批准并合并变更到目标分支。",
              rework: "已打回返工，工作树与 CLI 会话已保留。",
              reject: "已否定并丢弃该任务工作树。",
              continue_review: "已放行，后台将继续验证与审查。",
            };
            state.reworkOpen = false;
            state.steerDraft = "";
            let notified = false;
            if (state.notifyConversation && cb.host.canMessage()) {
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
              text: msgMap[decision] + (notified ? " 已通知主对话继续。" : ""),
            };
            await cb.onRefresh();
            return;
          }
        } catch (err) {
          state.feedback = { tone: "danger", text: `调用异常：${String(err)}` };
        } finally {
          state.submitting = false;
          cb.onRerender();
        }
      };

      if (mergeError) {
        const failure = spot.appendChild(el("div", "alert danger merge-failure"));
        failure.setAttribute("role", "alert");
        failure.appendChild(el("strong", "", "合入失败"));
        failure.appendChild(el("pre", "raw-pre", mergeError));
        const button = failure.appendChild(el("button", "btn", "带失败原因打回返工"));
        button.type = "button";
        button.disabled = state.submitting;
        button.addEventListener("click", () => void submitDecision("rework", `请修复合入失败的原因。\n${mergeError}`));
      }

      const actions = spot.appendChild(el("div", "action-row decision-actions"));
      if (reviewBypassed && approval.can_continue_review) {
        const continueBtn = actions.appendChild(el("button", "btn btn-success", "放行并继续验证/审查"));
        continueBtn.type = "button";
        continueBtn.disabled = state.submitting;
        continueBtn.addEventListener("click", () => void submitDecision("continue_review"));
      }
      const approveBtn = el("button", reviewBypassed ? "btn btn-warn" : "btn btn-success",
        state.submitting ? "处理中..." : reviewBypassed
          ? (skipArmed ? "确认跳过审查直接合并" : "跳过审查直接合并") : "批准并合并");
      approveBtn.type = "button";
      approveBtn.disabled = state.submitting;
      approveBtn.addEventListener("keydown", (event) => {
        if (reviewBypassed && event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
      });
      approveBtn.addEventListener("click", (event) => {
        if (!reviewBypassed || !(event.detail > 1)) void submitDecision("approve");
      });
      actions.appendChild(approveBtn);

      const reworkBtn = el("button", `btn${state.reworkOpen ? " active" : ""}`, state.reworkOpen ? "收起返工指引" : "打回返工");
      reworkBtn.type = "button";
      reworkBtn.disabled = state.submitting;
      reworkBtn.setAttribute("aria-expanded", String(state.reworkOpen));
      reworkBtn.addEventListener("click", () => {
        state.reworkOpen = !state.reworkOpen;
        state.rejectArmed = false;
        state.skipReviewApprovalId = null;
        cb.onRerender();
      });
      actions.appendChild(reworkBtn);

      const rejectBtn = el(
        "button",
        `btn btn-danger${state.rejectArmed ? " is-armed" : ""}`,
        state.rejectArmed ? "确认否定并丢弃" : "否定并丢弃"
      );
      rejectBtn.type = "button";
      rejectBtn.disabled = state.submitting;
      rejectBtn.addEventListener("click", () => void submitDecision("reject"));
      actions.appendChild(rejectBtn);

      if (cb.host.canMessage()) {
        actions.appendChild(renderNotifyToggle(state));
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
        textarea.addEventListener("input", () => {
          state.steerDraft = textarea.value;
        });
        drawer.appendChild(textarea);

        const quickRow = drawer.appendChild(el("div", "chip-row"));
        for (const preset of QUICK_STEERS) {
          const qBtn = el("button", "chip-btn", preset);
          qBtn.type = "button";
          qBtn.addEventListener("click", () => {
            state.steerDraft = state.steerDraft ? `${state.steerDraft}\n${preset}` : preset;
            cb.onRerender();
          });
          quickRow.appendChild(qBtn);
        }

        const rwActions = drawer.appendChild(el("div", "action-row"));
        const sendRw = el("button", "btn btn-warn", "发送返工指令");
        sendRw.type = "button";
        sendRw.disabled = state.submitting;
        sendRw.addEventListener("click", () => void submitDecision("rework", state.steerDraft));
        rwActions.appendChild(sendRw);
      }
    }
  } else if (task.status === "failed" || task.status === "cancelled") {
    const errCard = root.appendChild(el("section", "card spotlight tone-danger"));
    errCard.appendChild(el("div", "alert danger", task.error || `任务状态：${taskStatusLabel(task.status)}`));
    if (task.kind === "cli_exec") {
      const actions = errCard.appendChild(el("div", "action-row"));
      const retryBtn = el("button", "btn btn-sm", "重新执行 (Retry)");
      retryBtn.type = "button";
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
        const resumeBtn = el("button", "btn btn-sm", "在原工作树恢复 (Resume)");
        resumeBtn.type = "button";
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
  }

  if (isLive || task.live_activity?.recent?.length) {
    root.appendChild(renderLiveActivity(task, isLive));
  }

  // Round summary + changed files (always visible even in inline mode)
  const highlightSummary = !approval && (isLive || task.status === "completed" || task.status === "waiting_for_approval");
  const summaryTone = highlightSummary ? ` spotlight tone-${tone}` : "";
  const summaryCard = root.appendChild(el("section", `card${summaryTone}`));
  const sumTop = summaryCard.appendChild(el("div", "row-between"));
  sumTop.appendChild(el("h2", "card-title", `Round ${active.round} 执行摘要`));

  if (hasOtherRounds) {
    const switcher = sumTop.appendChild(el("div", "pill-row"));
    for (const key of ["latest" as const, ...rounds.map((r) => r.round)]) {
      const btn = el(
        "button",
        `chip-btn ${state.selectedRound === key ? "active" : ""}`,
        key === "latest" ? "最新" : `R${key}`
      );
      btn.type = "button";
      btn.disabled = state.submitting;
      btn.setAttribute("aria-pressed", String(state.selectedRound === key));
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
  if (active.checkpoint_ref && task.worktree_path && task.worktree_exists &&
      ["waiting_for_approval", "failed", "cancelled"].includes(task.status) &&
      (!isCurrent || task.status !== "waiting_for_approval")) {
    summaryCard.appendChild(renderRollbackActions(task, active.round, isPending, state, cb));
  }
  const roundLedger = renderUsageLedger(active.usage, active.duration_sec);
  if (roundLedger) summaryCard.appendChild(roundLedger);
  summaryCard.appendChild(renderPipeline(task, approval, round));
  if (isCurrent && isLive && task.kind !== "cli_exec") {
    summaryCard.appendChild(renderTaskProgress(task.status, task.progress));
  }

  // Changed files chips: click name -> lazy Diff tab; click ↗ -> open source file in IDE aux pane
  const files = active.changed_files || approval?.changed_files || [];
  if (files.length) {
    const fileSec = summaryCard.appendChild(el("div", "sub-block"));
    fileSec.appendChild(el("div", "label", `变更文件（${files.length} 个：点文件名看 Diff，点 ↗ 打开源码）`));
    const chips = fileSec.appendChild(el("div", "chip-row"));
    for (const fp of files) {
      const group = chips.appendChild(el("span", "file-chip-group"));
      const diffBtn = el("button", "file-chip mono", fp);
      diffBtn.type = "button";
      diffBtn.title = `查看 ${fp} 的 Diff`;
      diffBtn.addEventListener("click", () => {
        state.inlineMode = false;
        state.activeTab = "diff";
        if (state.diffState) state.diffState.selectedFile = fp;
        cb.onRerender();
      });
      group.appendChild(diffBtn);

      const jumpBtn = el("button", "file-chip-jump", "↗");
      jumpBtn.type = "button";
      jumpBtn.title = `在侧边栏打开源码：${fp}`;
      jumpBtn.addEventListener("click", () => void handleOpenFile(fp));
      group.appendChild(jumpBtn);
    }
  }

  const coderPanel = summaryCard.appendChild(el("section", "coder-summary-panel"));
  coderPanel.appendChild(el("h3", "", "Coder 总结"));
  renderRichSummary(
    coderPanel.appendChild(el("div", "rich-text")),
    active.coder_summary || (isCurrent && !approval?.checkpoint_round && task.status !== "queued" && task.final_message) ||
      (isCurrent && task.status === "running" ? "正在执行中..." : "暂无输出总结。"),
    handleOpenFile
  );

  const checkScope = `${task.task_id}:${state.selectedRound}:${active.round}`;
  if (state.checkScope !== checkScope) {
    state.checkScope = checkScope;
    state.checkOpen = {};
  }
  renderChecksCard(summaryCard, task.task_id, active, state.checkOpen, cb.host, handleOpenFile, setNotice);

  // Compact inline mode stops here with a quick "查看代码 Diff" CTA
  if (state.inlineMode) {
    if (files.length || approval?.has_diff) {
      const footer = root.appendChild(el("div", "inline-footer"));
      const openDiff = el("button", "btn btn-sm", `展开代码 Diff（${files.length} 文件）`);
      openDiff.type = "button";
      openDiff.addEventListener("click", () => {
        state.inlineMode = false;
        state.activeTab = "diff";
        cb.onRerender();
      });
      footer.appendChild(openDiff);
    }
    return;
  }

  // Full Brief Mode: Goal + Tabs (Timeline / Diff Stat / Lazy Diff)
  renderGoal(root, spec.prompt, state, handleOpenFile);

  const tabsBar = root.appendChild(el("div", "tabs-bar"));
  const tabs: Array<[BriefViewState["activeTab"], string]> = [
    ["timeline", "执行脉络与事件"],
    ["stat", "变更统计"],
    ["diff", `代码 Diff${files.length ? ` (${files.length})` : ""}`],
  ];
  for (const [key, label] of tabs) {
    const btn = el("button", `tab-btn ${state.activeTab === key ? "active" : ""}`, label);
    btn.type = "button";
    btn.addEventListener("click", () => {
      state.activeTab = key;
      cb.onRerender();
    });
    tabsBar.appendChild(btn);
  }

  const tabBody = root.appendChild(el("section", "card"));
  if (state.activeTab === "timeline") {
    const metaRow = tabBody.appendChild(el("div", "pill-row"));
    if (spec.repo_root) metaRow.appendChild(el("span", "pill mono muted", `repo: ${spec.repo_root}`));
    if (task.worktree_branch) metaRow.appendChild(el("span", "pill mono muted", `branch: ${task.worktree_branch}`));
    if (spec.allowed_paths) {
      metaRow.appendChild(el("span", "pill muted", `allowed: ${spec.allowed_paths.join(", ") || "[]"}`));
    }
    if (spec.forbidden_paths?.length) {
      metaRow.appendChild(el("span", "pill danger", `forbidden: ${spec.forbidden_paths.join(", ")}`));
    }

    if (task.steering_messages?.length) {
      const steerSec = tabBody.appendChild(el("div", "sub-block"));
      steerSec.appendChild(el("div", "label", `历史返工指引（${task.steering_messages.length} 次）`));
      const ul = steerSec.appendChild(el("ul", "event-list"));
      for (const s of task.steering_messages) {
        ul.appendChild(el("li", "", `#${s.seq ?? ""} ${s.instruction || ""}`));
      }
    }

    const evHead = tabBody.appendChild(el("div", "row-between sub-block"));
    const events = task.events || [];
    const filtered = state.showRawEvents ? events : events.filter((e) => !isRawEvent(e));
    evHead.appendChild(
      el("div", "label", `任务事件流（显示 ${filtered.length} / 总计 ${task.events_total ?? events.length}）`)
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
      for (const ev of [...filtered].reverse().slice(0, 60)) {
        const li = list.appendChild(el("li", "event-item"));
        li.appendChild(el("span", "mono muted", formatTime(ev.timestamp)));
        li.appendChild(el("span", "pill mono muted", ev.event_type || "event"));
        li.appendChild(el("span", "", ev.message || ""));
      }
    }
  } else if (state.activeTab === "stat") {
    const statText = approval?.diff_stat || active.diff_stat || "";
    if (statText) {
      tabBody.appendChild(el("pre", "raw-pre", statText));
    } else {
      tabBody.appendChild(el("div", "empty-box", "当前任务未附带 Diff Stat。"));
    }
  } else if (state.activeTab === "diff" && state.diffState) {
    renderLazyDiffPanel(tabBody, state.diffState, cb.rpc, cb.onRerender, {
      host: cb.host,
      repoRoot,
      onNotice: setNotice,
    });
  }
}
