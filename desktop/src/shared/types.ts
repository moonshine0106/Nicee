export type BridgeErrorCode =
  | "DB_NOT_FOUND"
  | "DB_BUSY"
  | "DB_ERROR"
  | "INVALID_ARGS"
  | "FRAME_TOO_LARGE"
  | "QUEUE_FULL"
  | "CANCELLED"
  | "INTERRUPTED"
  | "UNKNOWN_HANDLE"
  | "BRIDGE_CLOSED"
  | "UNAUTHORIZED_IPC"
  | "STALE_GENERATION"
  | "HASH_MISMATCH"
  | "NATIVE_AUTH_DECLINED"
  | "WORKER_UNAVAILABLE"
  | "UNSAFE_FLAG_REJECTED";

export interface BridgeErrorPayload {
  code: BridgeErrorCode | string;
  message: string;
}

export type ThemePreference = "system" | "light" | "dark";

export interface AppMeta {
  theme: ThemePreference;
  appName: string;
  version: string;
}

/* ========================= Mission Studio DTOs ========================= */

export type StageId = "plan" | "plan_review" | "implement" | "code_review";
export const PROVIDER_LABELS = {
  antigravity: "Antigravity", codex: "Codex", deepseek_harness: "DeepSeek Harness", opencode: "OpenCode",
  claude_code: "Claude Code",
} as const;
export type ModelProvider = keyof typeof PROVIDER_LABELS;
export const ACTIVE_PROVIDERS = Object.keys(PROVIDER_LABELS) as ModelProvider[];
export function providerLabel(id: string) {
  return Object.hasOwn(PROVIDER_LABELS, id) ? PROVIDER_LABELS[id as ModelProvider] : id;
}
export type ReasoningLevel = "off" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra";
export type WorkflowNodeKind = "plan" | "execute" | "review" | "summarize";
export type ExecuteNodeMode = "answer" | "modify_code";
export type ReviewNodeTarget = "auto" | "plan" | "candidate_diff" | "review_feedback";
export type CandidateSourcePolicy = "auto" | "base" | "explicit";
export type GatePolicy = "run" | "defer";

export interface StageModelSelection {
  provider: ModelProvider;
  native_model: string;
  reasoning_level: string;
  is_custom?: boolean;
}

export interface WorkflowNodePosition {
  x: number;
  y: number;
}

export interface WorkflowNodeDto {
  node_id: string;
  kind: WorkflowNodeKind;
  title: string;
  model: StageModelSelection;
  instructions: string;
  execution_mode?: ExecuteNodeMode;
  review_target?: ReviewNodeTarget;
  candidate_source_policy?: CandidateSourcePolicy;
  selected_source_node_ids?: string[];
  gate_policy?: GatePolicy;
  pause_after_complete?: boolean;
  auto_rework?: boolean;
  rework_target_node_id?: string;
  max_rework_rounds?: number;
  position: WorkflowNodePosition;
}

export interface WorkflowEdgeDto {
  edge_id: string;
  source_node_id: string;
  target_node_id: string;
}

export type ReviewMode = "light" | "standard" | "strict";

export interface WorkflowGraphDto {
  delivery_mode?: "auto_merge" | "confirm" | "candidate" | "competition";
  review_mode?: ReviewMode;
  format_version: 2;
  nodes: WorkflowNodeDto[];
  edges: WorkflowEdgeDto[];
}

export type WorkflowValidationCode =
  | "EMPTY_GRAPH"
  | "INVALID_COMPETITION"
  | "DUPLICATE_NODE_ID"
  | "INVALID_NODE_TITLE"
  | "INVALID_NODE_MODEL"
  | "INVALID_CANDIDATE_SOURCE"
  | "INVALID_REWORK_TARGET"
  | "SELF_LOOP"
  | "DANGLING_EDGE"
  | "DUPLICATE_EDGE"
  | "CYCLE";

export interface WorkflowValidationIssue {
  code: WorkflowValidationCode;
  message: string;
  node_ids: string[];
  edge_ids: string[];
}

export interface WorkflowValidationResult {
  validForSave: boolean;
  runnable: boolean;
  issues: WorkflowValidationIssue[];
  errorNodeIds: string[];
  errorEdgeIds: string[];
}

export type WorkflowAdvisoryCode =
  | "CROSS_PROVIDER_HIGH_RISK_MIX"
  | "MULTI_CANDIDATE_DIRECT_REVIEW"
  | "DEFERRED_GATE_WITHOUT_DOWNSTREAM_GATE_NODE";

export interface WorkflowAdvisory {
  code: WorkflowAdvisoryCode;
  severity: "warning";
  title: string;
  message: string;
  node_ids: string[];
}

export interface ModelCatalogEntry {
  provider: ModelProvider;
  native_model: string;
  supported_reasoning_levels: string[];
  available: boolean;
  note?: string;
}

export interface MissionPreset {
  preset_id: string;
  name: string;
  stage_models: Record<StageId, StageModelSelection>;
  workflow_version?: 1 | 2;
  workflow?: WorkflowGraphDto;
  created_at: string;
  updated_at: string;
}

export type GateMode = "local" | "strict_offline";
export type GateSource = "auto" | "manual";
export type AutoRouteMode = "off" | "template";

export interface GateEnvironmentDto {
  local_ready: boolean;
  strict_offline_ready: boolean;
  strict_offline_network_policy: string;
  strict_offline_reason: string;
}

export interface ProviderStatusDto {
  provider: ModelProvider;
  status: "ready" | "not_installed" | "auth_required" | "auth_unknown" | "no_models" | "probe_failed" | "error";
  auth_status?: string;
  installed: boolean | null;
  authenticated: boolean | null;
  models_available: boolean;
  cli_version?: string | null;
  error?: string | null;
}
export interface ModelDiscoveryDto {
  models_catalog: ModelCatalogEntry[];
  providers_status: ProviderStatusDto[];
}

export interface BoundWorkspaceInfo {
  discovery_pending?: boolean;
  providers_status?: ProviderStatusDto[];
  gate_environment?: GateEnvironmentDto;
  workspace_handle: string;
  repo_label: string;
  repo_common_dir_sha256: string;
  target_branch: string;
  head_sha: string;
  working_tree_clean: boolean;
  models_catalog: ModelCatalogEntry[];
  git_isolation_ok: boolean;
  warnings: string[];
}

export interface MissionSummaryDto {
  parent_mission_id?: string;
  source_version?: number;
  source_node?: string;
  source_sha?: string;
  mission_handle: string;
  mission_id: string;
  workspace_handle: string;
  goal: string;
  status: string;
  current_stage: StageId;
  owner_generation: number;
  pause_reason: string | null;
  target_branch: string;
  base_commit_sha?: string;
  canonical_plan_sha256?: string | null;
  plan_summary?: string | null;
  created_at: string;
  updated_at: string;
  workflow_is_dag?: boolean;
}

export interface ModelSpeechChunk {
  seq: string;
  ts: string;
  text: string;
  node_id: string;
  attempt_no: number | null;
  native_model: string | null;
}

export interface ModelSpeechPage {
  chunks: ModelSpeechChunk[];
  cursor: string;
  has_more: boolean;
}

export interface MissionEventDto {
  model_activity?: {
    node_id: string; attempt_no: number; title?: string; native_model?: string;
    phase?: "waiting_for_model" | "active" | "waiting_for_approval" | "extended";
    action?: "retry" | "pause" | "preserve";
    failure?: "idle_timeout" | "hard_timeout" | "transport_interrupted";
    reason?: string; elapsed_s?: number; idle_s?: number; idle_timeout_s?: number; hard_timeout_s?: number;
  };
  seq: string;
  mission_handle: string;
  stage_id: StageId;
  provider: ModelProvider | string;
  native_model: string;
  kind: string;
  summary: string;
  ts: string;
}

export function approvalChangedDuringRead(
  before: MissionDetailDto | null | undefined, current: MissionDetailDto | null | undefined, incoming: MissionDetailDto,
): boolean {
  const s = incoming.summary;
  return Boolean(current && current.summary.mission_handle === s.mission_handle &&
    current.summary.workspace_handle === s.workspace_handle && current.summary.mission_id === s.mission_id &&
    current.summary.owner_generation >= s.owner_generation &&
    current.pending_approval?.approval_id !== (before?.summary.mission_handle === s.mission_handle
      ? before.pending_approval?.approval_id : undefined));
}

export interface ApprovalPromptDto {
  approval_handle: string;
  approval_id: string;
  mission_handle: string;
  mission_id: string;
  owner_generation: number;
  stage_id: StageId | string;
  node_id?: string | null;
  node_title?: string | null;
  node_kind?: string | null;
  provider: ModelProvider | string;
  native_model: string;
  operation_kind: string;
  operation_summary: string;
  operation_summary_sha256: string;
  command_preview?: string;
  target_paths?: string[];
  risk_level: string;
  created_at: string;
}

export type WorkflowRunStatus = "queued" | "running" | "completed" | "failed" | "cancelled" | "paused_for_human";
export type WorkflowNodeRunStatus =
  | "pending"
  | "ready"
  | "running"
  | "awaiting_approval"
  | "awaiting_human"
  | "paused_conflict"
  | "paused_unknown"
  | "completed"
  | "failed"
  | "blocked"
  | "cancelled";
export type WorkflowReviewVerdict = "approved" | "changes_requested" | "needs_human";

export interface WorkflowNodeInputSourceDto {
  source_node_id: string;
  title: string;
  kind: WorkflowNodeKind | string;
  review_verdict?: WorkflowReviewVerdict | string | null;
  summary?: string;
  output_text?: string;
  output_char_count?: number;
  output_truncated?: boolean;
  candidate_id?: string;
  candidate_head_sha?: string;
}

export interface WorkflowNodeRunDto {
  id: string;
  mission_id: string;
  node_id: string;
  kind: WorkflowNodeKind | string;
  title: string;
  attempt_no: number;
  status: WorkflowNodeRunStatus | string;
  review_verdict: WorkflowReviewVerdict | string | null;
  provider: ModelProvider | string;
  native_model: string;
  reasoning_level: string;
  input_sources: WorkflowNodeInputSourceDto[];
  output_text: string;
  output_char_count?: number;
  output_truncated?: boolean;
  output_json: Record<string, unknown>;
  error_code: string | null;
  error_message: string | null;
  worktree_path?: string | null;
  candidate_branch?: string | null;
  target_base_commit_sha?: string | null;
  worktree_start_commit_sha?: string | null;
  candidate_id?: string | null;
  candidate_head_sha?: string | null;
  parent_candidate_ids?: string[];
  conflict_info?: Record<string, unknown>;
  started_at: string | null;
  ended_at: string | null;
}

export interface WorkflowCandidateGateDto {
  gate_evidence_id: string;
  gate_id: string;
  gate_index: number;
  argv: string[];
  passed: boolean;
  exit_code: number;
  sandbox_backend: string;
  sandbox_enforced: boolean;
  network_policy: string;
  network_isolated: boolean;
  worktree_clean_after: boolean;
  status: string;
  invalidation_reason: string;
  created_at: string;
}

export interface WorkflowCandidateReviewDto {
  candidate_id?: string;
  mission_id?: string;
  gate_commands_sha256?: string;
  same_provider_review?: boolean;
  diff_truncated?: boolean;
  suggestions?: string[];
  unverified?: string[];
  resolved_ids?: string[];
  blocking_issues?: string[];
  verdict_summary?: string;
  evidence_id: string;
  receipt_id: string;
  reviewer_provider: ModelProvider | string;
  reviewer_model: string;
  verdict: WorkflowReviewVerdict | string;
  target_base_commit_sha: string;
  candidate_head_sha: string;
  target_head_sha_at_review: string;
  diff_sha256: string;
  full_diff_reviewed: boolean;
  status: string;
  invalidation_reason: string;
  created_at: string;
}

export interface WorkflowMergeAuthorizationDto {
  approval_id: string;
  candidate_id: string;
  receipt_id: string;
  binding_snapshot_sha256: string;
  target_base_commit_sha: string;
  reviewed_candidate_sha: string;
  old_target_sha: string;
  status: string;
  worktree_sync_status: string;
  merged_commit_sha: string | null;
  revoked_reason: string;
  created_at: string;
}

export interface WorkflowCandidateMergeSnapshotDto {
  same_provider_review?: boolean;
  diff_truncated?: boolean;
  mission_id: string;
  candidate_id: string;
  owner_generation: number;
  receipt_id: string;
  binding_snapshot_sha256: string;
  workflow_snapshot_sha256?: string;
  plan_output_sha256?: string;
  target_base_commit_sha: string;
  candidate_ref: string;
  reviewed_candidate_sha: string;
  target_ref: string;
  old_target_sha: string;
  diff_sha256: string;
  gate_receipt_ids_sha256: string;
  protected_paths_touched: string[];
}

export interface GateFailureDto {
  error_code:
    | "QUALITY_GATE_INFRA_FAILURE"
    | "QUALITY_GATE_CODE_FAILURE"
    | "AUTO_GATE_ENV_UNSUPPORTED"
    | "AUTO_GATE_NO_TESTS_FOUND";
  category: string;
  reason: string;
  summary: string;
}

export interface AutoGateDetectionDto {
  status: "ready" | "no_tests_found" | "env_unsupported" | string;
  commands: Array<{ gate_name: string; argv: string[] }>;
  reason: string;
  detail: string;
  missing_runtime: string;
  detected_stack: string;
}

export type VerificationStatus = "passed" | "failed" | "unverified";

export interface AcceptanceCriterionDto {
  previous_status?: VerificationStatus;
  regression?: boolean;
  policy?: RetentionPolicy;
  id: string;
  requirement: string;
  status: VerificationStatus;
  source: "review" | "plan" | "user" | "web";
  evidence: string;
  verification: string;
}

export interface WebInteractionDto {
  kind: "speed" | "playback" | "theme" | "persistTheme" | "range";
  label: string;
  status: VerificationStatus;
  action: string;
  before: string;
  after: string;
  detail: string;
}

export interface WebStepDto {
  index: number;
  action: "input" | "click" | "key" | "range" | "reload" | "capture" | "assert";
  status: VerificationStatus;
  target: string;
  expected: string;
  actual: string;
}

export interface WorkflowCandidateDto {
  acceptance?: AcceptanceCriterionDto[];
  web?: {
    status: "passed" | "failed" | "unknown";
    entry?: string;
    method?: "loopback";
    screenshot?: boolean;
    image_sha256?: string;
    before_image_sha256?: string;
    steps?: WebStepDto[];
    step_count?: number;
    verified?: string[];
    unverified?: string[];
    interactions?: WebInteractionDto[];
    errors: string[];
  };
  same_provider_review?: boolean;
  diff_truncated?: boolean;
  gate_failure?: GateFailureDto | null;
  auto_gate_detection?: AutoGateDetectionDto | null;
  candidate_id: string;
  mission_id: string;
  node_id: string;
  attempt_no: number;
  version_no: number;
  supersedes_candidate_id: string | null;
  branch_name: string;
  worktree_path: string;
  target_base_commit_sha: string;
  worktree_start_commit_sha: string;
  candidate_head_sha: string;
  diff_sha256: string;
  plan_output_sha256?: string;
  has_code_changes: boolean;
  files_changed: string[];
  protected_paths_touched: string[];
  protected_authorized: boolean;
  is_high_risk: boolean;
  contributing_providers: string[];
  eligible_reviewer_providers: string[];
  parent_candidate_ids: string[];
  gates_configured: boolean;
  gates_passed: boolean;
  gates: WorkflowCandidateGateDto[];
  reviews: WorkflowCandidateReviewDto[];
  merge_authorizations: WorkflowMergeAuthorizationDto[];
  has_inflight_merge?: boolean;
  ready_to_merge: boolean;
  pending_merge_confirmation: WorkflowCandidateMergeSnapshotDto | null;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface WorkflowCandidateDiffPageDto {
  candidate_id: string;
  target_base_commit_sha: string;
  candidate_head_sha: string;
  diff_sha256: string;
  diff_stat: string;
  files_changed: string[];
  protected_paths_touched: string[];
  offset_chars: number;
  limit_chars: number;
  total_chars: number;
  has_more: boolean;
  next_offset: number | null;
  diff_chunk: string;
}

export interface WorkflowNodeOutputChunkDto {
  mission_id: string;
  node_id: string;
  attempt_no: number;
  status: WorkflowNodeRunStatus | string;
  review_verdict: WorkflowReviewVerdict | string | null;
  offset: number;
  limit: number;
  total_chars: number;
  has_more: boolean;
  next_offset: number | null;
  output_text: string;
}

export interface WorkflowNodeOutputResult {
  ok: boolean;
  chunk?: WorkflowNodeOutputChunkDto;
  error?: BridgeErrorPayload;
}

export type RetentionPolicy = "keep" | "flexible" | "retired";
export interface InheritedRequirement {
  id: string;
  requirement: string;
  policy: RetentionPolicy;
  previous_status: VerificationStatus;
  recommendation?: { kind: "keep" | "replace" | "retire"; policy: RetentionPolicy; reason: string };
}
export interface IterationRef { candidate_id: string; candidate_head_sha: string }
export interface VersionRef extends IterationRef { mission_handle: string }
export interface FileChanges {
  changes: Array<{path: string; status: "A" | "D" | "M" | "T"}>;
  truncated: boolean;
}
export interface IterationSource extends IterationRef {
  mission_id: string;
  node_id: string;
  version_no: number;
}
export interface IterationInput {
  source: IterationRef | null;
  policies: Record<string, RetentionPolicy>;
}
export interface IterationChoice extends IterationInput { route: string; token: string }
export interface IterationPreview {
  source: IterationSource | null;
  target_branch: string;
  target_sha: string;
  requirements: InheritedRequirement[];
  new_requirements?: Array<{ requirement: string; reason: string; replaces_id?: string }>;
  recommended: string;
  reason: string;
  options: Array<{ id: string; label: string; description: string; calls: number; delivery_mode?: string }>;
  token: string;
}
export interface WorkflowRunDetailDto {
  iteration?: {
    source: IterationSource | null;
    requirements: InheritedRequirement[];
    new_requirements?: Array<{ requirement: string; reason: string; replaces_id?: string }>;
    route: string;
    label: string;
    calls: number;
    target_sha: string;
  } | null;
  mission_id: string;
  format_version: number;
  snapshot: WorkflowGraphDto;
  parent_mission_id?: string | null;
  dependency?: { mission_id: string; title: string; status: string } | null;
  inputs?: { reader: string; files: { name: string; mime: string }[]; summary?: string; error?: string };
  change_targets?: string[];
  requirements?: Array<{ seq: number; node_id: string; attempt_no: number; request: string }>;
  rework?: {
    limits: { review: number; test: number; candidate: number; total: number };
    review: number; test: number; total: number; bootstrap: number; timeout: number; manual: number;
    entries: Array<{ id: string; kind: "review" | "test" | "bootstrap" | "manual"; source: string; reason: string;
      evidence_head?: string }>;
  };
  snapshot_sha256: string;
  max_concurrency: number;
  status: WorkflowRunStatus | string;
  target_branch: string;
  base_commit_sha: string;
  gate_commands?: Array<{ gate_index: number; gate_name: string; argv: string[] }>;
  gate_commands_sha256?: string;
  gate_source?: GateSource;
  gate_kind?: "web" | "auto" | "custom";
  candidates?: WorkflowCandidateDto[];
  nodes: WorkflowNodeRunDto[];
  created_at: string;
  updated_at: string;
}

export type ObservationKind = "observed" | "estimated" | "unknown" | "partial";

export interface MissionProviderTelemetryDto {
  provider: string;
  call_count: number;
  observed_call_count: number;
  timed_call_count?: number;
  unknown_call_count: number;
  rate_limited_count: number;
  total_duration_s: number;
  observed_total_tokens: number | null;
}

export interface CostTotals {
  calls: number;
  duration_s: number;
  timed: number;
  measured: number;
  estimated: number;
  measured_tokens: number | null;
  estimated_tokens: number | null;
}
export interface ProjectBill {
  mission_id: string;
  current: CostTotals;
  lineage: CostTotals & { tasks: number; covered: number };
  project: CostTotals & { tasks: number; covered: number };
  providers: Array<CostTotals & {provider: string}>;
  planning_calls: number;
}

export interface MissionTelemetrySummaryDto {
  mission_id: string;
  observation: ObservationKind | string;
  total_calls: number;
  observed_calls: number;
  estimated_calls: number;
  unknown_calls: number;
  rate_limited_calls: number;
  total_duration_s: number;
  observed_input_tokens: number | null;
  observed_cached_input_tokens: number | null;
  observed_output_tokens: number | null;
  observed_reasoning_tokens: number | null;
  observed_total_tokens: number | null;
  by_provider: MissionProviderTelemetryDto[];
  gate_timing?: { record_count: number; timed_count: number; duration_s: number | null };
}

export interface ProviderQuotaSnapshotDto {
  provider: string;
  limit_id: string;
  plan_type: string;
  primary_used_percent: number | null;
  primary_window_mins: number | null;
  primary_resets_at: number | null;
  secondary_used_percent: number | null;
  secondary_window_mins: number | null;
  secondary_resets_at: number | null;
  ordinary_usage_allowed: boolean | null;
  rate_limit_reached_type: string;
  cooldown_until_epoch_s: number | null;
  observation: ObservationKind | string;
  observed_at: string;
}

export interface MissionBudgetSummaryDto {
  mission_id: string;
  reserved_calls: number;
  dispatched_calls: number;
  settled_calls: number;
  refunded_calls: number;
  effective_used_calls: number;
  by_provider: Record<
    string,
    {
      reserved: number;
      dispatched: number;
      settled: number;
      refunded: number;
      effective_used: number;
    }
  >;
}

export interface MissionDetailDto {
  summary: MissionSummaryDto;
  events: MissionEventDto[];
  pending_approval: ApprovalPromptDto | null;
  last_unanswered_approval?: { status: "timeout" | "expired" | "cancelled"; summary: string } | null;
  workflow_run?: WorkflowRunDetailDto | null;
  telemetry_summary?: MissionTelemetrySummaryDto | null;
  budget_summary?: MissionBudgetSummaryDto | null;
  provider_quotas?: ProviderQuotaSnapshotDto[];
  legacy_steps?: Array<{
    step_id: string;
    stage: number;
    round_no: number;
    native_model: string;
    status: string;
  }>;
}

export type WorkflowEvent =
  | {
      type: "mission_events_batch";
      mission_handle: string;
      events: MissionEventDto[];
    }
  | {
      type: "mission_state_changed";
      detail: MissionDetailDto;
    }
  | {
      type: "approval_requested";
      approval: ApprovalPromptDto;
    }
  | {
      type: "workflow_worker_status";
      connected: boolean;
      error?: BridgeErrorPayload | null;
    };

export interface SelectWorkspaceOutcome {
  cancelled: boolean;
  workspace?: BoundWorkspaceInfo;
  error?: BridgeErrorPayload;
}

export interface SavePresetRequest {
  preset_id?: string;
  name: string;
  stage_models: Record<StageId, StageModelSelection>;
  workflow_version?: 1 | 2;
  workflow?: WorkflowGraphDto;
}

export type WorkflowSourceKind = "manual" | "auto_route" | "generated";

export type ProjectNotes = Record<"preferences" | "launch" | "tests" | "decisions", string>;
export interface WishFile {
  name: string;
  mime: "image/png" | "image/jpeg" | "text/plain";
  data: string;
}

export interface LaunchMissionRequest {
  attachments?: WishFile[];
  review_mode?: ReviewMode;
  gate_mode?: GateMode;
  gate_source?: GateSource;
  gate_kind?: "web" | "auto" | "custom";
  auto_route_mode?: AutoRouteMode;
  workspace_handle: string;
  goal: string;
  stage_models: Record<StageId, StageModelSelection>;
  pause_after_plan_approved: boolean;
  gate_commands: string[][];
  workflow?: WorkflowGraphDto;
  max_concurrency?: number;
  workflow_source?: WorkflowSourceKind;
  enforce_generated_policy?: boolean;
  declared_protected_paths?: string[];
  project_policy_id?: string;
}

export interface ProjectPolicyDto {
  policy_id: string;
  repo_common_dir_sha256: string;
  policy_version_sha256: string;
  target_branch: string;
  allowed_write_globs: string[];
  allowed_command_prefixes: string[][];
  frozen_gate_commands: Array<{
    gate_index: number;
    gate_name: string;
    argv: string[];
    argv_sha256: string;
  }>;
  frozen_gate_commands_sha256: string;
  max_calls_per_mission: number;
  max_concurrency: number;
  allow_network: false;
  auto_merge_local: boolean;
  signed_by_human: boolean;
  signed_at: string;
  expires_at: string;
  revoked_at: string | null;
  revoke_reason: string;
  currently_valid: boolean;
  validity_reason: string;
}

export interface SignProjectPolicyRequest {
  workspace_handle: string;
  target_branch: string;
  allowed_write_globs: string[];
  allowed_command_prefixes?: string[][];
  gate_commands?: string[][];
  max_calls_per_mission?: number;
  max_concurrency?: number;
  allow_network?: false;
  auto_merge_local?: boolean;
  expires_at: string;
}

export interface RevokeProjectPolicyRequest {
  workspace_handle: string;
  policy_id: string;
  reason?: string;
}

export interface ProjectPolicyResult {
  ok: boolean;
  cancelled?: boolean;
  policy?: ProjectPolicyDto | null;
  policies?: ProjectPolicyDto[];
  revoked?: boolean;
  error?: BridgeErrorPayload;
}

export interface PreviewWorkflowRouteRequest {
  workspace_handle: string;
  goal: string;
  allow_write?: boolean;
  pause_after_plan_approved?: boolean;
  gate_commands?: string[][];
}

export interface WorkflowRouteWarningDto {
  code: string;
  severity: string;
  message: string;
}

export interface WorkflowRoutePreviewDto {
  template_id: "micro" | "lean" | "standard" | "deep" | "readonly" | "competition" | "generated" | string;
  source: string;
  risk_level: "low" | "medium" | "high" | string;
  is_high_risk: boolean;
  matched_protected_paths: string[];
  reasons: string[];
  warnings: WorkflowRouteWarningDto[];
  requires_human_confirmation: boolean;
  recommend_on_demand_generation: boolean;
  deliverable: boolean;
  allow_write: boolean;
  codex_quota_pressure: string;
  independent_reviewer_available: boolean;
  eligible_final_review_providers: string[];
  estimated_node_count: number;
  estimated_calls: number;
  workflow: WorkflowGraphDto;
  planner_calls_used?: number;
}

export interface PreviewWorkflowRouteResult {
  ok: boolean;
  auto_route_enabled?: boolean;
  route?: WorkflowRoutePreviewDto;
  error?: BridgeErrorPayload;
}

export interface GenerateWorkflowDagResult {
  ok: boolean;
  decision?: WorkflowRoutePreviewDto | null;
  fallback_decision?: WorkflowRoutePreviewDto | null;
  calls_used?: number;
  max_calls?: number;
  requires_human?: boolean;
  error?: BridgeErrorPayload;
}

export type MissionRecoveryAction = "resume" | "force_takeover" | "abort";

export interface MissionRecoveryRequest {
  mission_handle: string;
  owner_generation: number;
  action: MissionRecoveryAction;
  confirm_takeover?: boolean;
}

export type WorkflowCheckpointAction = "continue" | "rework" | "abort";

export interface ConfirmWorkflowCheckpointRequest {
  mission_handle: string;
  node_id: string;
  attempt_no: number;
  owner_generation: number;
  action: WorkflowCheckpointAction;
  comment?: string;
}

export interface ResumeWorkflowQuotaNodeRequest {
  mission_handle: string;
  node_id: string;
  attempt_no: number;
  owner_generation: number;
  clear_cooldown?: boolean;
}

export interface ResolveApprovalRequest {
  approval_handle: string;
  mission_handle: string;
  mission_id: string;
  owner_generation: number;
  operation_summary_sha256: string;
  decision: "approve" | "deny";
}

export interface ConfirmCandidateMergeRequest {
  mission_handle: string;
  mission_id: string;
  candidate_id: string;
  owner_generation: number;
  receipt_id: string;
  binding_snapshot_sha256: string;
  target_base_commit_sha: string;
  candidate_ref: string;
  reviewed_candidate_sha: string;
  target_ref: string;
  old_target_sha: string;
  diff_sha256: string;
  gate_receipt_ids_sha256: string;
}

export type RecoverWorkflowWriteNodeAction =
  | "adopt_committed_candidate"
  | "commit_and_continue"
  | "retry_clean"
  | "abort";

export interface RecoverWorkflowWriteNodeRequest {
  mission_handle: string;
  mission_id: string;
  owner_generation: number;
  node_id: string;
  attempt_no: number;
  action: RecoverWorkflowWriteNodeAction;
}

export interface AuthorizeCandidateProtectedPathsRequest {
  mission_handle: string;
  mission_id: string;
  candidate_id: string;
  owner_generation: number;
  approved: boolean;
  expected_candidate_head_sha?: string;
  expected_target_base_sha?: string;
  comment?: string;
}

export interface MissionActionResult {
  ok: boolean;
  mission?: MissionDetailDto;
  error?: BridgeErrorPayload;
}

export interface NiceDesktopApi {
  getAppMeta: () => Promise<AppMeta>;
  setTheme: (theme: ThemePreference) => Promise<boolean>;
  windowMinimize: () => Promise<void>;
  windowToggleMaximize: () => Promise<void>;
  windowClose: () => Promise<void>;

  // Mission Studio APIs
  selectWorkspaceDialog: (mode?: "open" | "create") => Promise<SelectWorkspaceOutcome>;
  webResult: (mission: string, candidate: string, action: "open" | "image" | "beforeImage" | "folder", expectedHead?: string) =>
    Promise<{ ok: boolean; image?: string; error?: BridgeErrorPayload }>;
  openWorkspace: (workspaceHandle: string) => Promise<{ ok: boolean; error?: BridgeErrorPayload }>;
  discoverModels: (workspaceHandle: string | null, background?: boolean) => Promise<{ ok: boolean; discovery?: ModelDiscoveryDto; error?: BridgeErrorPayload }>;
  listPresets: () => Promise<MissionPreset[]>;
  savePreset: (req: SavePresetRequest) => Promise<{ ok: boolean; preset?: MissionPreset; error?: BridgeErrorPayload }>;
  deletePreset: (presetId: string) => Promise<{ ok: boolean; error?: BridgeErrorPayload }>;
  previewWorkflowRoute: (req: PreviewWorkflowRouteRequest) => Promise<PreviewWorkflowRouteResult>;
  generateWorkflowDag: (req: PreviewWorkflowRouteRequest) => Promise<GenerateWorkflowDagResult>;
  onNoticeOpen: (listener: (workspace: string, mission: string) => void) => () => void;
  projectNotes: (handle: string, notes?: ProjectNotes) =>
    Promise<{ ok: boolean; notes?: Partial<ProjectNotes>; error?: BridgeErrorPayload }>;
  advanceQueue: (mission: string) => Promise<MissionActionResult>;
  previewIteration: (handle: string, generation: number, request: string, input: IterationInput) =>
    Promise<{ ok: boolean; preview?: IterationPreview; error?: BridgeErrorPayload }>;
  submitWish: (handle: string, generation: number, request: string, node: string | null,
    iteration?: IterationChoice) => Promise<MissionActionResult>;
  launchMission: (req: LaunchMissionRequest) => Promise<MissionActionResult>;
  listMissions: (workspaceHandle?: string) => Promise<{ ok: boolean; missions: MissionSummaryDto[]; error?: BridgeErrorPayload }>;
  getMissionDetail: (missionHandle: string) => Promise<MissionActionResult>;
  getProjectBill: (missionHandle: string) => Promise<{ok: boolean; bill?: ProjectBill; error?: BridgeErrorPayload}>;
  getVersionFileChanges: (left: VersionRef, right: VersionRef) =>
    Promise<{ok: boolean; error?: BridgeErrorPayload} & Partial<FileChanges>>;
  getModelSpeech: (missionHandle: string, cursor: string) => Promise<{
    ok: boolean; page?: ModelSpeechPage; error?: BridgeErrorPayload;
  }>;
  getWorkflowNodeOutput: (req: {
    mission_handle: string;
    node_id: string;
    attempt_no: number;
    offset?: number;
    limit?: number;
  }) => Promise<WorkflowNodeOutputResult>;
  recoverMission: (req: MissionRecoveryRequest) => Promise<MissionActionResult>;
  confirmWorkflowCheckpoint: (req: ConfirmWorkflowCheckpointRequest) => Promise<MissionActionResult>;
  resumeWorkflowQuotaNode: (req: ResumeWorkflowQuotaNodeRequest) => Promise<MissionActionResult>;
  resolveApproval: (
    req: ResolveApprovalRequest,
  ) => Promise<{ ok: boolean; approved: boolean; cancelled?: boolean; mission?: MissionDetailDto; error?: BridgeErrorPayload }>;
  getWorkflowCandidateDiff: (req: {
    mission_handle: string;
    candidate_id: string;
    offset_chars?: number;
    limit_chars?: number;
  }) => Promise<{ ok: boolean; page?: WorkflowCandidateDiffPageDto; error?: BridgeErrorPayload }>;
  authorizeWorkflowCandidateProtectedPaths: (
    req: AuthorizeCandidateProtectedPathsRequest,
  ) => Promise<MissionActionResult & { cancelled?: boolean }>;
  configureWorkflowGates: (req: {
    mission_handle: string;
    gate_commands: string[][];
  }) => Promise<MissionActionResult>;
  runWorkflowCandidateGates: (req: {
    mission_handle: string;
    candidate_id: string;
  }) => Promise<MissionActionResult>;
  runWorkflowCandidateReview: (req: {
    mission_handle: string;
    candidate_id: string;
    reviewer_provider: ModelProvider;
    reviewer_model: string;
    reasoning_level?: string;
  }) => Promise<MissionActionResult>;
  rebaseWorkflowCandidate: (req: {
    mission_handle: string;
    candidate_id: string;
  }) => Promise<MissionActionResult>;
  confirmWorkflowCandidateMerge: (
    req: ConfirmCandidateMergeRequest,
  ) => Promise<{ ok: boolean; merged?: boolean; cancelled?: boolean; mission?: MissionDetailDto; error?: BridgeErrorPayload }>;
  recoverWorkflowWriteNode: (
    req: RecoverWorkflowWriteNodeRequest,
  ) => Promise<MissionActionResult & { cancelled?: boolean }>;
  resolveWorkflowConflict: (req: {
    mission_handle: string;
    node_id: string;
    action: "pick_candidate" | "abort_node";
    candidate_id?: string;
  }) => Promise<MissionActionResult>;
  getProjectPolicy: (workspaceHandle: string) => Promise<ProjectPolicyResult>;
  signProjectPolicy: (req: SignProjectPolicyRequest) => Promise<ProjectPolicyResult>;
  revokeProjectPolicy: (req: RevokeProjectPolicyRequest) => Promise<ProjectPolicyResult>;
  onWorkflowEvent: (cb: (event: WorkflowEvent) => void) => () => void;
}

const WORKFLOW_HANDLE_RE = /^[wma]_[A-Za-z0-9_-]{1,64}$/;
const SEQ_DECIMAL_RE = /^(0|[1-9][0-9]{0,19})$/;
export const MODEL_ID_RE = /^[A-Za-z0-9._:/-]{1,80}$/;
export const SHA256_HEX_RE = /^[0-9a-fA-F]{64}$/;
export const GIT_SHA_HEX_RE = /^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$/;

export type OpaqueHandleKind = "w" | "m" | "a";

export function isValidOpaqueHandle(value: unknown, kind: OpaqueHandleKind): value is string {
  if (typeof value !== "string") {
    return false;
  }
  return value.startsWith(`${kind}_`) && WORKFLOW_HANDLE_RE.test(value);
}

export function isValidModelId(value: unknown): value is string {
  return typeof value === "string" && MODEL_ID_RE.test(value);
}

export function isValidSha256Hex(value: unknown): value is string {
  return typeof value === "string" && SHA256_HEX_RE.test(value);
}

export function isValidGitShaHex(value: unknown): value is string {
  return typeof value === "string" && GIT_SHA_HEX_RE.test(value);
}

export function isValidSafeInt(value: unknown, min = 0, max = Number.MAX_SAFE_INTEGER): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
}

export function isValidDecimalSeq(value: unknown): value is string {
  return typeof value === "string" && SEQ_DECIMAL_RE.test(value);
}

export function compareDecimalSeq(a: string, b: string): number {
  if (a === b) return 0;
  if (a.length !== b.length) return a.length < b.length ? -1 : 1;
  return a < b ? -1 : 1;
}
