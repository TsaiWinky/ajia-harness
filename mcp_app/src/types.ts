export type JsonObject = Record<string, unknown>;

export function isRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

export type SvgDataUrl = `data:image/svg+xml${string}`;

export interface CliSpec {
  prompt?: string;
  repo_root?: string;
  role?: string | null;
  agent?: string | null;
  sandbox?: string | null;
  model?: string | null;
  effort?: string | null;
  auto_review?: boolean | null;
  review_policy?: Record<string, unknown> | null;
  allowed_paths?: string[] | null;
  forbidden_paths?: string[] | null;
  verify_commands?: Array<string | string[]> | null;
}

export interface HostVerificationResult {
  command: string | string[];
  passed?: boolean;
  timed_out?: boolean;
  cancelled?: boolean;
  returncode?: number | null;
  duration_sec?: number;
  output_tail?: string;
}

export interface HostVerification {
  all_passed?: boolean | null;
  snapshot_matches?: boolean;
  passed_count?: number;
  total?: number;
  results?: HostVerificationResult[];
}

export interface PrecheckItem extends Required<HostVerificationResult> {
  name: string;
  matched_files: string[];
  command: string[];
  on_fail: "auto_rework" | "escalate" | "warn";
}

export interface PrecheckSummary {
  all_passed: boolean;
  total: number;
  passed_count: number;
  failed_count: number;
  action: "pass" | PrecheckItem["on_fail"];
  rework_instruction: string | null;
  escalation_reason: string | null;
  results: PrecheckItem[];
}

export interface CommitPreflight {
  all_passed: boolean;
  action: "pass" | "auto_rework" | "escalate";
  commit_subject: string;
  snapshot_tree: string;
  reason: string;
  results: (Omit<Required<HostVerificationResult>, "command"> & { name: string })[];
}

export interface AiReview {
  decision?: string;
  verdict?: string;
  risk_level?: string;
  test_audit_passed?: boolean | null;
  tests_passed?: boolean | null;
  summary?: string;
  escalation_reason?: string;
  rework_instruction?: string;
  reviewer_model?: string;
  reviewer_effort?: string;
  model?: string;
  effort?: string;
  host_verification?: HostVerification | null;
  prechecks?: PrecheckSummary | null;
  commit_preflight?: CommitPreflight | null;
  policy_checks?: Record<string, unknown> | null;
}

export interface TaskEvent {
  seq?: number;
  timestamp?: number;
  event_type?: string;
  message?: string;
  data?: Record<string, unknown>;
}

export interface SteeringMessage {
  seq?: number;
  instruction?: string;
  timestamp?: number;
}

export interface LiveActivityItem {
  ts: number;
  seq: number;
  kind: "read" | "edit" | "command" | "search" | "message" | "review" | "tool";
  summary: string;
  target: string | null;
  source: "coder" | "reviewer" | "system";
}

export interface LiveActivity {
  phase: "queued" | "creating_worktree" | "coding" | "prechecking" | "commit_preflight" | "verifying" | "reviewing"
    | "waiting_for_approval" | "completed" | "failed" | "cancelled";
  phase_started_at: number | null;
  current_action: string | null;
  recent: LiveActivityItem[];
}

export interface UsageBucket {
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  cache_hit_rate: number | null;
  duration_sec: number;
  turns: number;
  cost_usd?: number;
}

export interface TaskUsage {
  coder: UsageBucket;
  reviewer: UsageBucket;
  total: UsageBucket;
}

export interface CompletionEvidence {
  process_exit_ok?: boolean | null;
  host_verified?: boolean | null;
  reviewer_verdict?: string | null;
  test_audit_passed?: boolean | null;
  zero_diff?: boolean | null;
}

export interface TaskRound {
  round: number;
  rework_count?: number;
  started_at?: number;
  finished_at?: number;
  stage_finished_at?: Record<string, number>;
  coder_summary?: string | null;
  steering_instruction?: string | null;
  changed_files?: string[];
  diff_stat?: string;
  checkpoint_ref?: string | null;
  snapshot?: [string, string] | null;
  host_verification?: HostVerification | null;
  prechecks?: PrecheckSummary | null;
  commit_preflight?: CommitPreflight | null;
  ai_review?: AiReview | null;
  completion_evidence?: CompletionEvidence;
  outcome?: string;
  usage?: TaskUsage;
  duration_sec?: number;
}

export type ApprovalDecision = "approve" | "reject" | "rework" | "continue_review";

export interface ApprovalRecord {
  approval_id: string;
  status: string;
  operation?: string;
  created_at?: number;
  expires_at?: number;
  remaining_sec?: number;
  is_pending?: boolean;
  changed_files?: string[];
  snapshot?: [string, string] | null;
  diff_stat?: string;
  has_diff?: boolean;
  diff_preview_chars?: number;
  resolution_source?: string;
  resolved_at?: number;
  checkpoint_round?: number | null;
  commit_subject?: string | null;
  escalation_reason?: string | null;
  review_bypassed?: boolean;
  missing_gates?: string[];
  can_continue_review?: boolean;
}

export interface ApprovalHistoryEntry {
  approval_id: string;
  round: number;
  status: string;
  resolved_at: number;
  resolution_source: string | null;
  trusted: boolean;
  created_at: number;
}

export interface TaskRecord {
  last_event_seq?: number;
  task_id: string;
  label: string;
  kind?: string;
  status: string;
  progress?: number;
  current_step?: number;
  total_steps?: number;
  created_at?: number;
  updated_at?: number;
  error?: string | null;
  merge_error?: string | null;
  final_message?: string | null;
  worktree_path?: string | null;
  worktree_exists?: boolean;
  pending_cleanup?: { prune?: boolean } | null;
  worktree_branch?: string | null;
  thread_id?: string | null;
  rework_count?: number;
  depends_on?: string[];
  cli_spec?: CliSpec;
  approval?: ApprovalRecord | null;
  approval_history?: ApprovalHistoryEntry[];
  ai_review?: AiReview | null;
  host_verification?: HostVerification | null;
  completion_evidence?: CompletionEvidence;
  rounds?: TaskRound[];
  live_activity?: LiveActivity;
  usage?: TaskUsage;
  active_round_usage?: TaskUsage;
  active_round_prechecks?: PrecheckSummary;
  active_round_host_verification?: HostVerification;
  active_round_completion_evidence?: CompletionEvidence;
  active_round_commit_preflight?: CommitPreflight;
  active_round_stage_finished_at?: Record<string, number>;
  steering_messages?: SteeringMessage[];
  events?: TaskEvent[];
  events_total?: number;
}

export interface DiffLine {
  type: "context" | "add" | "del" | "meta";
  old_line: number | null;
  new_line: number | null;
  content: string;
}

export interface DiffHunk {
  header: string;
  old_start: number;
  old_count: number;
  new_start: number;
  new_count: number;
  lines: DiffLine[];
}

export interface ParsedDiffFile {
  path: string;
  old_path: string | null;
  status: "added" | "deleted" | "renamed" | "modified";
  additions: number;
  deletions: number;
  is_binary: boolean;
  hunks: DiffHunk[];
}

export interface ParsedDiff {
  files: ParsedDiffFile[];
  total_additions: number;
  total_deletions: number;
  total_files: number;
  truncated: boolean;
}

export interface TaskCounts {
  queued: number;
  running: number;
  waiting_for_approval: number;
  completed: number;
  failed: number;
  cancelled: number;
  total: number;
}

export interface DaemonInfo {
  pid?: number;
  base_url?: string | null;
  uptime_sec?: number;
}

export interface UiPreferences {
  locale?: "zh" | "en" | null;
}

export interface UiPreferencesPayload {
  ok?: boolean;
  ui_preferences?: UiPreferences;
  error?: string;
}

interface ConsolePayload {
  mode?: string;
  ui_preferences?: UiPreferences;
  daemon_conflict?: boolean;
  daemon_unreachable?: boolean;
  daemon_url?: string | null;
  error?: string;
}

export interface DashboardPayload extends ConsolePayload {
  view?: "dashboard";
  daemon?: DaemonInfo | null;
  counts?: TaskCounts;
  tasks?: TaskRecord[];
}

export interface BriefPayload extends ConsolePayload {
  load_brief?: boolean;
  view?: "brief" | "inline";
  timed_out?: boolean;
  task?: TaskRecord;
  approval?: ApprovalRecord | null;
  has_diff?: boolean;
  approval_url?: string | null;
}

export interface DiffPayload {
  mode?: string;
  task_id: string;
  round?: number;
  round_unavailable?: boolean;
  file_path?: string | null;
  changed_files?: string[];
  diff?: string;
  truncated?: boolean;
  source?: string;
  archive_status?: "complete" | "partial" | "missing";
  parsed_diff?: ParsedDiff;
  error?: string;
}

export interface PrunePayload {
  ok?: boolean;
  pruned_count?: number;
  error?: string;
  signInRequired?: boolean;
}

export interface ResolveApprovalPayload {
  signInRequired?: boolean;
  mode?: string;
  ok?: boolean;
  task?: TaskRecord;
  error?: string;
}
