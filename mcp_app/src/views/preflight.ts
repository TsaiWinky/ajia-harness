import { getLocale } from "../i18n";
import * as icons from "../icons";
import { el } from "../markdown";
import { isRecord, type JsonObject } from "../types";
import type { DashboardCallbacks } from "./dashboard";

export const ALL_ROLES = "__all__";

export interface RolePreflightResult {
  role: string;
  report: JsonObject | null;
  failed?: boolean;
}

export class PreflightState {
  open = false;
  roles: string[] = [];
  role = "";
  repo = "";
  repoTouched = false;
  checkAuth = false;
  pending: "roles" | "check" | null = null;
  failed = false;
  reports: RolePreflightResult[] = [];
  requestSeq = 0;
}

function label(zh: string, en: string) {
  return getLocale() === "en" ? en : zh;
}

function repoBasename(path: string): string {
  return path.replaceAll("\\", "/").split("/").filter(Boolean).at(-1) || path;
}

function issueHint(issue: JsonObject) {
  const cli = issue.agent === "claude" ? "claude" : "codex";
  const hints: Record<string, string> = {
    invalid_request: "Check the task parameters and review policy.",
    invalid_root: "Enter an accessible directory on the host.",
    role_unavailable: "Check the role and CLI settings in agents.json.",
    sandbox_unsupported: "Check the role's sandbox setting. Read-only tasks require Codex.",
    git_missing: "Install Git and check the host PATH.",
    git_unavailable: "Check repository permissions and retry.",
    not_git_worktree: "Write tasks require a Git checkout. Check the path and Git trust settings.",
    no_commit: "Check that HEAD points to a commit.",
    worktree_not_writable: "Check write access to the repository, Git metadata and worktree directory.",
    target_dirty: "The task starts from HEAD. Commit or stash tracked changes in the target checkout before merging.",
    target_unknown: "Could not check tracked changes. Check git status before merging.",
    cli_missing: "Check PATH or set " + cli.toUpperCase() + "_BIN on the host.",
    signed_out: "Sign in on the host with " + (cli === "claude" ? "claude auth login." : "codex login."),
    auth_unknown: "Check the login status of " + cli + " manually.",
    reviewer_unavailable: "Check reviewer_role and the read-only Codex role in agents.json.",
    verification_missing: "Independent verification is missing. Configure repo_verify_commands for this repository in agents.json to enable automatic merging.",
    verify_unauthorized: "Check the list of trusted verification commands in agents.json.",
    invalid_policy: "Check verification and precheck settings in agents.json.",
    manual_review: "Automatic review is off. Changes need human approval.",
    manual_merge: "Policy requires manual merge approval even after a successful review.",
    dependency_missing: "Upstream task was not found. Check depends_on.",
    dependency_failed: "An upstream task failed or was cancelled. Use a completed upstream task instead.",
    dependency_waiting: "Runs after all upstream tasks complete successfully.",
  };
  const fallback = String(issue.hint || issue.code);
  return label(fallback, hints[String(issue.code)] || fallback);
}

function mergeBadgeInfo(merge: unknown): { tone: string; text: string } | null {
  switch (merge) {
    case "eligible":
      return { tone: "ok", text: label("可自动合并", "Auto-merge eligible") };
    case "manual":
      return { tone: "warn", text: label("需人工确认合并", "Manual merge approval") };
    case "blocked":
      return { tone: "danger", text: label("暂不可合并", "Merge blocked") };
    case "unknown":
      return { tone: "warn", text: label("合并状态未知", "Merge unknown") };
    case "not_applicable":
      return { tone: "muted", text: label("只读任务", "Read-only") };
    default:
      return null;
  }
}

function cliAuthLabel(cli: JsonObject): { tone: string; text: string } {
  const text = !cli.available ? label("未找到", "missing")
    : cli.auth === "signed_in" ? label("已登录", "signed in")
    : cli.auth === "signed_out" ? label("未登录", "signed out")
    : cli.auth === "unknown" ? label("登录状态未知", "login unknown")
    : label("已找到 · 未查登录", "found · login unchecked");
  const tone = !cli.available || cli.auth === "signed_out" ? "danger"
    : cli.auth === "signed_in" ? "ok"
    : cli.auth === "unknown" ? "warn"
    : "muted";
  return { tone, text };
}

function sandboxLabel(sandbox: unknown): string {
  if (sandbox === "read-only") return label("只读", "read-only");
  if (sandbox === "workspace-write") return label("写入", "write");
  return "";
}

function roleOutcome(item: RolePreflightResult): { tone: string; text: string } {
  if (item.failed || !item.report) {
    return { tone: "danger", text: label("检查失败", "Failed") };
  }
  const report = item.report;
  if (report.can_dispatch === false) {
    return { tone: "danger", text: label("无法派单", "Blocked") };
  }
  if (report.merge === "blocked") {
    return { tone: "danger", text: label("暂不可合并", "Merge blocked") };
  }
  if (report.merge === "manual") {
    return { tone: "warn", text: label("需人工确认合并", "Manual merge approval") };
  }
  if (report.merge === "eligible") {
    return { tone: "ok", text: label("可自动合并", "Auto-merge") };
  }
  if (report.status === "ready") {
    return { tone: "ok", text: label("可派单", "Ready") };
  }
  return { tone: "warn", text: label("可派单 · 有提示", "With warnings") };
}

export async function loadPreflightRoles(
  state: PreflightState,
  cb: DashboardCallbacks,
  defaultRepo?: string
): Promise<void> {
  if (!state.repoTouched && !state.repo && defaultRepo) {
    state.repo = defaultRepo;
  }
  if (state.pending) {
    cb.onRerender();
    return;
  }
  const seq = ++state.requestSeq;
  state.pending = "roles";
  state.failed = false;
  cb.onRerender();
  try {
    const result = await cb.rpc.roles();
    if (seq !== state.requestSeq) return;
    if (result.error || result.ok === false || !isRecord(result.roles)) {
      state.failed = true;
    } else {
      state.roles = Object.keys(result.roles);
      const validSelection = (state.role === ALL_ROLES && state.roles.length > 1) || state.roles.includes(state.role);
      if (!validSelection) {
        state.role = state.roles.length > 1 ? ALL_ROLES : (state.roles[0] || "");
      }
    }
  } catch {
    if (seq === state.requestSeq) state.failed = true;
  } finally {
    if (seq === state.requestSeq) {
      state.pending = null;
      cb.onRerender();
    }
  }
}

async function runPreflightCheck(state: PreflightState, cb: DashboardCallbacks): Promise<void> {
  const repoRoot = state.repo.trim();
  const targetRoles = state.role === ALL_ROLES ? [...state.roles] : state.role ? [state.role] : [];
  if (state.pending || !targetRoles.length || !repoRoot) return;

  const seq = ++state.requestSeq;
  state.pending = "check";
  state.failed = false;
  state.reports = [];
  cb.onRerender();
  try {
    const results = await Promise.all(targetRoles.map(async (roleName): Promise<RolePreflightResult> => {
      try {
        const result = await cb.rpc.roles({
          repo_root: repoRoot,
          role: roleName,
          check_auth: state.checkAuth,
        });
        if (result.error || result.ok === false || !isRecord(result.preflight) || typeof result.preflight.can_dispatch !== "boolean") {
          return { role: roleName, report: null, failed: true };
        }
        return { role: roleName, report: result.preflight };
      } catch {
        return { role: roleName, report: null, failed: true };
      }
    }));
    if (seq !== state.requestSeq) return;
    if (results.every((item) => item.failed)) {
      state.failed = true;
    } else {
      state.reports = results;
    }
  } finally {
    if (seq === state.requestSeq) {
      state.pending = null;
      cb.onRerender();
    }
  }
}

function renderSingleReport(root: HTMLElement, report: JsonObject) {
  const blocked = report.can_dispatch === false;
  const tone = blocked ? "danger" : report.status === "ready" ? "ok" : "warn";
  const area = root.appendChild(el("div", `preflight-report tone-${tone}`));
  area.setAttribute("role", "status");

  const headline = blocked ? label("无法派单", "Resolve blockers first")
    : report.merge === "blocked" ? label("可派单，但当前无法合并", "Can dispatch · Merge blocked")
    : report.merge === "manual" ? label("可派单，需人工确认合并", "Ready to dispatch · Manual merge approval")
    : report.status === "ready" ? label("可派单", "Ready to dispatch")
    : label("可派单（有提示）", "Can dispatch with warnings");

  const verdict = area.appendChild(el("div", "preflight-verdict"));
  const title = verdict.appendChild(el("strong", "preflight-headline"));
  title.appendChild(blocked ? icons.xCircle() : report.status === "ready" ? icons.checkCircle() : icons.alertTriangle());
  title.appendChild(el("span", "", headline));

  const mergeBadge = mergeBadgeInfo(report.merge);
  if (mergeBadge) {
    verdict.appendChild(el("span", `pill ${mergeBadge.tone}`, mergeBadge.text));
  }

  const facts: Array<{ tone: string; text: string }> = [];
  for (const [key, name] of [["worker", label("执行", "Worker")], ["reviewer", label("审查", "Reviewer")]]) {
    const cli = report[key];
    if (!isRecord(cli)) continue;
    const auth = cliAuthLabel(cli);
    facts.push({ tone: auth.tone, text: `${name} ${String(cli.agent)} (${auth.text})` });
  }
  if (report.git === "ready") {
    facts.push({ tone: "ok", text: label("Git 工作区可用", "Git checkout ready") });
  }
  if (typeof report.verify_command_count === "number") {
    facts.push({
      tone: report.verify_command_count > 0 ? "ok" : "muted",
      text: label(`独立验证 ${report.verify_command_count} 项`, `${report.verify_command_count} verify cmd`),
    });
  }
  if (facts.length) {
    const factsRow = area.appendChild(el("div", "preflight-facts"));
    for (const fact of facts) {
      factsRow.appendChild(el("span", `pill ${fact.tone}`, fact.text));
    }
  }

  const issueItems = Array.isArray(report.issues) ? report.issues.filter(isRecord) : [];
  if (issueItems.length) {
    const list = area.appendChild(el("ul", "preflight-issues"));
    for (const issue of issueItems) {
      const level = issue.level === "block" ? "danger" : issue.level === "info" ? "info" : "warn";
      const item = list.appendChild(el("li", `preflight-issue tone-${level}`));
      const iconWrap = item.appendChild(el("span", "preflight-issue-icon"));
      iconWrap.appendChild(level === "danger" ? icons.xCircle() : level === "info" ? icons.infoCircle() : icons.alertTriangle());
      item.appendChild(el("span", "", issueHint(issue)));
    }
  }

  if (report.merge === "eligible") {
    area.appendChild(el("p", "preflight-eligible-note", label(
      "已满足自动合并的前置条件，实际合并前仍需通过审查和策略检查。",
      "Eligible for auto-merge pending actual review and policy checks."
    )));
  }
}

function renderMultiReport(root: HTMLElement, results: RolePreflightResult[]) {
  const total = results.length;
  const failedCount = results.filter((item) => item.failed || !item.report).length;
  const blockedCount = results.filter((item) => !item.failed && item.report?.can_dispatch === false).length;
  const readyCount = total - failedCount - blockedCount;
  const anyBlocked = readyCount < total;
  const anyWarning = results.some((item) =>
    item.report && (item.report.status !== "ready" || item.report.merge === "blocked" || item.report.merge === "manual")
  );
  const tone = anyBlocked ? "danger" : anyWarning ? "warn" : "ok";
  const area = root.appendChild(el("div", `preflight-report is-multi tone-${tone}`));
  area.setAttribute("role", "status");

  const headline = blockedCount > 0 && failedCount > 0
    ? label("部分角色无法派单，另有检查失败", "Some roles blocked, some checks failed")
    : blockedCount === total
      ? label("全部角色无法派单", "All roles blocked")
      : blockedCount > 0
        ? label("部分角色无法派单", "Some roles blocked")
        : failedCount > 0
          ? label("部分角色检查失败", "Some role checks failed")
          : anyWarning
            ? label("全部角色可派单（有提示）", "All roles can dispatch with warnings")
            : label("全部角色可派单", "All roles ready to dispatch");

  const verdict = area.appendChild(el("div", "preflight-verdict"));
  const title = verdict.appendChild(el("strong", "preflight-headline"));
  title.appendChild(anyBlocked ? icons.xCircle() : anyWarning ? icons.alertTriangle() : icons.checkCircle());
  title.appendChild(el("span", "", headline));
  verdict.appendChild(el("span", `pill ${tone}`, label(`${readyCount}/${total} 可派单`, `${readyCount}/${total} ready`)));

  // Deduplicate shared environment facts across roles.
  const cliFacts = new Map<string, { tone: string; text: string }>();
  let gitReady = false;
  let verifyCount: number | null = null;
  for (const { report } of results) {
    if (!report) continue;
    for (const key of ["worker", "reviewer"] as const) {
      const cli = report[key];
      if (!isRecord(cli) || typeof cli.agent !== "string") continue;
      if (!cliFacts.has(cli.agent)) {
        const auth = cliAuthLabel(cli);
        cliFacts.set(cli.agent, { tone: auth.tone, text: `${cli.agent} (${auth.text})` });
      }
    }
    if (report.git === "ready") gitReady = true;
    if (typeof report.verify_command_count === "number" && verifyCount === null) {
      verifyCount = report.verify_command_count;
    }
  }
  const facts: Array<{ tone: string; text: string }> = [...cliFacts.values()];
  if (gitReady) facts.push({ tone: "ok", text: label("Git 工作区可用", "Git checkout ready") });
  if (verifyCount !== null) {
    facts.push({
      tone: verifyCount > 0 ? "ok" : "muted",
      text: label(`独立验证 ${verifyCount} 项`, `${verifyCount} verify cmd`),
    });
  }
  if (facts.length) {
    const factsRow = area.appendChild(el("div", "preflight-facts"));
    for (const fact of facts) {
      factsRow.appendChild(el("span", `pill ${fact.tone}`, fact.text));
    }
  }

  // Per-role status matrix.
  const roleList = area.appendChild(el("ul", "preflight-role-list"));
  for (const item of results) {
    const outcome = roleOutcome(item);
    const row = roleList.appendChild(el("li", `preflight-role-item tone-${outcome.tone}`));
    const iconWrap = row.appendChild(el("span", "preflight-role-icon"));
    iconWrap.appendChild(outcome.tone === "danger" ? icons.xCircle() : outcome.tone === "ok" ? icons.checkCircle() : icons.alertTriangle());

    const meta = row.appendChild(el("div", "preflight-role-meta"));
    meta.appendChild(el("span", "preflight-role-name mono", item.role));
    const worker = item.report && isRecord(item.report.worker) ? item.report.worker : null;
    const subParts = [
      worker && typeof worker.agent === "string" ? worker.agent : "",
      item.report ? sandboxLabel(item.report.sandbox) : "",
    ].filter(Boolean);
    if (subParts.length) {
      meta.appendChild(el("span", "preflight-role-sub", subParts.join(" · ")));
    }
    row.appendChild(el("span", `pill ${outcome.tone}`, outcome.text));
  }

  // Deduplicate identical issues and tag with the affected roles.
  const groupedIssues = new Map<string, { level: string; text: string; roles: string[] }>();
  for (const item of results) {
    if (item.failed || !item.report) {
      const key = "__failed__";
      const existing = groupedIssues.get(key);
      if (existing) existing.roles.push(item.role);
      else groupedIssues.set(key, {
        level: "danger",
        text: label("检查请求失败，请确认服务状态后重试。", "Check request failed. Verify the service and retry."),
        roles: [item.role],
      });
      continue;
    }
    const issueItems = Array.isArray(item.report.issues) ? item.report.issues.filter(isRecord) : [];
    for (const issue of issueItems) {
      const level = issue.level === "block" ? "danger" : issue.level === "info" ? "info" : "warn";
      const text = issueHint(issue);
      const key = `${level}:${text}`;
      const existing = groupedIssues.get(key);
      if (existing) {
        if (!existing.roles.includes(item.role)) existing.roles.push(item.role);
      } else {
        groupedIssues.set(key, { level, text, roles: [item.role] });
      }
    }
  }

  if (groupedIssues.size) {
    const list = area.appendChild(el("ul", "preflight-issues"));
    for (const issue of groupedIssues.values()) {
      const row = list.appendChild(el("li", `preflight-issue tone-${issue.level}`));
      const iconWrap = row.appendChild(el("span", "preflight-issue-icon"));
      iconWrap.appendChild(issue.level === "danger" ? icons.xCircle() : issue.level === "info" ? icons.infoCircle() : icons.alertTriangle());
      const body = row.appendChild(el("span", "preflight-issue-body"));
      const scope = issue.roles.length === total ? label("全部角色", "all roles") : issue.roles.join(" · ");
      body.appendChild(el("span", "preflight-issue-scope mono", scope));
      body.appendChild(document.createTextNode(issue.text));
    }
  }

  if (results.some((item) => item.report?.merge === "eligible")) {
    area.appendChild(el("p", "preflight-eligible-note", label(
      "满足自动合并前置条件的角色，实际合并前仍需通过审查和策略检查。",
      "Roles eligible for auto-merge still require passing actual review and policy checks."
    )));
  }
}

// A dashboard refresh redraws the panel, but only a user action starts a request.
export function renderPreflightPanel(
  root: HTMLElement,
  state: PreflightState,
  cb: DashboardCallbacks,
  recentRepos: string[] = []
): void {
  if (!state.open) return;

  const section = root.appendChild(el("section", "card preflight-card"));
  section.id = "dashboard-preflight-panel";
  section.setAttribute("aria-label", label("派单前检查", "Dispatch check"));

  const closePanel = () => {
    state.open = false;
    cb.onRerender();
    document.getElementById("dashboard-preflight")?.focus({ preventScroll: true });
  };
  section.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.isComposing) {
      event.preventDefault();
      closePanel();
    }
  });

  const head = section.appendChild(el("div", "preflight-head"));
  const titleGroup = head.appendChild(el("div", "preflight-title-group"));
  const iconBadge = titleGroup.appendChild(el("span", "preflight-icon"));
  iconBadge.setAttribute("aria-hidden", "true");
  iconBadge.appendChild(icons.shieldCheck());
  const heading = titleGroup.appendChild(el("div", "preflight-heading"));
  heading.appendChild(el("h2", "card-title", label("派单前检查", "Dispatch check")));
  heading.appendChild(el("p", "preflight-subtitle", label(
    "按角色默认配置检查，不创建任务、不运行测试，也不检查模型额度。",
    "Checks role defaults without creating tasks, running tests, or probing quotas."
  )));

  const closeBtn = head.appendChild(el("button", "btn btn-xs dashboard-action preflight-close"));
  closeBtn.type = "button";
  closeBtn.dataset.dashboardFocus = "preflight-close";
  closeBtn.title = label("关闭", "Close");
  closeBtn.setAttribute("aria-label", label("关闭派单前检查", "Close dispatch check"));
  closeBtn.appendChild(icons.close());
  closeBtn.addEventListener("click", closePanel);

  const form = section.appendChild(el("div", "preflight-form"));

  const repoField = form.appendChild(el("label", "preflight-field preflight-field-repo"));
  repoField.appendChild(el("span", "preflight-label", label("仓库路径", "Repository path")));
  const repo = repoField.appendChild(el("input", "preflight-input preflight-repo mono"));
  repo.id = "preflight-repo";
  repo.type = "text";
  repo.dataset.dashboardFocus = "preflight-repo";
  repo.value = state.repo;
  repo.placeholder = label("输入本机仓库绝对路径，如 /path/to/repo", "Absolute path on host, e.g. /path/to/repo");
  repo.spellcheck = false;
  repo.addEventListener("compositionstart", () => { repo.dataset.composing = "true"; });
  repo.addEventListener("compositionend", () => { delete repo.dataset.composing; });

  if (recentRepos.length) {
    const datalist = repoField.appendChild(el("datalist"));
    datalist.id = "preflight-repo-suggestions";
    repo.setAttribute("list", datalist.id);
    for (const path of recentRepos) {
      datalist.appendChild(el("option")).value = path;
    }
  }

  const roleField = form.appendChild(el("label", "preflight-field preflight-field-role"));
  roleField.appendChild(el("span", "preflight-label", label("执行角色", "Role")));
  const role = roleField.appendChild(el("select", "preflight-select preflight-role"));
  role.dataset.dashboardFocus = "preflight-role";
  if (state.pending === "roles" && !state.roles.length) {
    role.appendChild(el("option", "", label("加载中…", "Loading…"))).value = "";
  } else {
    if (state.roles.length > 1) {
      role.appendChild(el("option", "", label(`全部角色 (${state.roles.length})`, `All roles (${state.roles.length})`))).value = ALL_ROLES;
    }
    for (const name of state.roles) role.appendChild(el("option", "", name)).value = name;
  }
  role.value = state.role;

  if (recentRepos.length) {
    const recentRow = section.appendChild(el("div", "preflight-recent"));
    recentRow.appendChild(el("span", "preflight-recent-label", label("最近仓库", "Recent")));
    const currentRepo = state.repo.trim();
    for (const path of recentRepos.slice(0, 3)) {
      const chip = recentRow.appendChild(el("button", `chip-btn preflight-repo-chip${currentRepo === path ? " active" : ""}`));
      chip.type = "button";
      chip.title = path;
      chip.disabled = state.pending !== null;
      chip.append(icons.folder(), el("span", "", repoBasename(path)));
      chip.addEventListener("click", () => {
        state.repo = path;
        state.repoTouched = true;
        state.reports = [];
        state.failed = false;
        cb.onRerender();
      });
    }
  }

  const footer = section.appendChild(el("div", "preflight-footer"));
  const authLabel = footer.appendChild(el("label", "preflight-auth"));
  authLabel.title = label("启用后会调用相关 CLI 的登录状态命令", "Runs the local CLI login status command when enabled");
  const auth = authLabel.appendChild(el("input"));
  auth.type = "checkbox";
  auth.dataset.dashboardFocus = "preflight-auth";
  auth.checked = state.checkAuth;
  authLabel.appendChild(el("span", "", label("检查 CLI 登录状态", "Check CLI login")));

  const checking = state.pending === "check";
  const submit = footer.appendChild(el("button", "btn btn-sm preflight-submit"));
  submit.type = "button";
  submit.dataset.dashboardFocus = "preflight-submit";
  const submitIcon = checking ? icons.loader() : icons.shieldCheck();
  if (checking) submitIcon.classList.add("is-spinning");
  submit.append(submitIcon, el("span", "", checking ? label("检查中…", "Checking…") : label("开始检查", "Run check")));

  const busy = state.pending !== null;
  repo.disabled = auth.disabled = checking;
  role.disabled = busy || !state.roles.length;
  submit.disabled = busy || !state.role || !state.repo.trim();

  submit.addEventListener("click", () => { if (!submit.disabled) void runPreflightCheck(state, cb); });
  repo.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.isComposing && !submit.disabled) void runPreflightCheck(state, cb);
  });

  function edit() {
    if (repo.value !== state.repo) state.repoTouched = true;
    state.repo = repo.value;
    state.role = role.value;
    state.checkAuth = auth.checked;
    submit.disabled = state.pending !== null || !state.role || !state.repo.trim();
    if (state.reports.length || state.failed) {
      state.reports = [];
      state.failed = false;
      cb.onRerender();
    }
  }
  repo.addEventListener("input", edit);
  role.addEventListener("change", edit);
  auth.addEventListener("change", edit);

  if (state.failed) {
    const alert = section.appendChild(el("div", "alert danger preflight-alert"));
    alert.append(icons.alertTriangle(), el("span", "", label(
      "检查失败，请确认服务正常运行且版本匹配，然后重新打开此面板。",
      "Check failed. Verify that the service is running and its version is compatible, then reopen this panel."
    )));
  } else if (state.pending !== "roles" && !state.roles.length) {
    const alert = section.appendChild(el("div", "alert warn preflight-alert"));
    alert.append(icons.alertTriangle(), el("span", "", label(
      "没有可用角色，请检查 agents.json。",
      "No roles available. Check agents.json."
    )));
  } else if (state.reports.length === 1 && state.reports[0].report) {
    renderSingleReport(section, state.reports[0].report);
  } else if (state.reports.length > 1) {
    renderMultiReport(section, state.reports);
  }
}
