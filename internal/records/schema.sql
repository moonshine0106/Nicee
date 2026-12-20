PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    run_id TEXT,
    approval_type TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    summary TEXT NOT NULL,
    request_json TEXT NOT NULL,
    status TEXT NOT NULL,
    decided_by TEXT,
    comment TEXT NOT NULL DEFAULT '',
    mission_id TEXT,
    mission_generation INTEGER,
    operation_summary_sha256 TEXT,
    deadline_at TEXT,
    dispatch_state TEXT,
    revoked_reason TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, status);

CREATE TABLE IF NOT EXISTS managed_worktrees (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    worktree_root TEXT NOT NULL,
    worktree_path TEXT NOT NULL UNIQUE,
    branch_name TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_worktrees_task ON managed_worktrees(task_id, status);

CREATE TABLE IF NOT EXISTS quality_gates (
    gate_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    gate_name TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    command TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    sandbox_backend TEXT NOT NULL DEFAULT '',
    sandbox_enforced INTEGER NOT NULL DEFAULT 0,
    network_policy TEXT NOT NULL DEFAULT 'unverified',
    network_isolated INTEGER NOT NULL DEFAULT 0,
    head_sha_before TEXT NOT NULL DEFAULT '',
    head_sha_after TEXT NOT NULL DEFAULT '',
    worktree_clean_after INTEGER NOT NULL DEFAULT 0,
    duration_s REAL NOT NULL DEFAULT 0.0,
    output_tail TEXT NOT NULL DEFAULT '',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    gate_index INTEGER NOT NULL DEFAULT 0,
    argv_json TEXT NOT NULL DEFAULT '[]',
    argv_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quality_gates_task_sha ON quality_gates(task_id, commit_sha, created_at);

CREATE TABLE IF NOT EXISTS review_receipts (
    receipt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    handoff_id TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    diff_complete INTEGER NOT NULL DEFAULT 0,
    diff_truncated INTEGER NOT NULL DEFAULT 0,
    full_diff_reviewed INTEGER NOT NULL DEFAULT 0,
    reviewer_profile TEXT NOT NULL,
    verdict TEXT NOT NULL,
    verdict_raw TEXT NOT NULL DEFAULT '',
    gate_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_receipts_task ON review_receipts(task_id, created_at);

CREATE TABLE IF NOT EXISTS missions (
    mission_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    repo_common_dir TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    pause_reason TEXT NOT NULL DEFAULT '',
    current_stage INTEGER NOT NULL DEFAULT 1,
    stage_models_json TEXT NOT NULL,
    high_risk_confirmed INTEGER NOT NULL DEFAULT 0,
    plan_rounds INTEGER NOT NULL DEFAULT 0,
    impl_rounds INTEGER NOT NULL DEFAULT 0,
    approved_plan_artifact_id TEXT,
    canonical_plan_sha256 TEXT,
    worktree_path TEXT,
    candidate_branch TEXT,
    candidate_head_sha TEXT,
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    latest_receipt_id TEXT,
    owner_generation INTEGER NOT NULL DEFAULT 1,
    supervisor_pid INTEGER,
    supervisor_create_time_ns INTEGER,
    worker_pid INTEGER,
    worker_create_time_ns INTEGER,
    job_tree_cleaned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_missions_status ON missions(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS mission_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    step_id TEXT,
    run_id TEXT,
    stage INTEGER,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mission_events_mission ON mission_events(mission_id, seq);

CREATE TABLE IF NOT EXISTS workflow_runs (
    mission_id TEXT PRIMARY KEY REFERENCES missions(mission_id) ON DELETE CASCADE,
    format_version INTEGER NOT NULL DEFAULT 2,
    snapshot_json TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    project_calls_dispatched INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL,
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_node_runs (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    review_verdict TEXT,
    provider TEXT NOT NULL,
    native_model TEXT NOT NULL,
    reasoning_level TEXT NOT NULL,
    input_sources_json TEXT NOT NULL DEFAULT '[]',
    output_text TEXT NOT NULL DEFAULT '',
    output_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    worktree_path TEXT,
    candidate_branch TEXT,
    target_base_commit_sha TEXT,
    worktree_start_commit_sha TEXT,
    candidate_id TEXT,
    candidate_head_sha TEXT,
    parent_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    conflict_info_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    ended_at TEXT,
    UNIQUE(mission_id, node_id, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_workflow_node_runs_mission_status
    ON workflow_node_runs(mission_id, status);

CREATE TABLE IF NOT EXISTS workflow_candidates (
    candidate_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    version_no INTEGER NOT NULL DEFAULT 1,
    supersedes_candidate_id TEXT,
    branch_name TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    worktree_start_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    has_code_changes INTEGER NOT NULL DEFAULT 0,
    files_changed_json TEXT NOT NULL DEFAULT '[]',
    protected_paths_touched_json TEXT NOT NULL DEFAULT '[]',
    is_high_risk INTEGER NOT NULL DEFAULT 0,
    contributing_providers_json TEXT NOT NULL DEFAULT '[]',
    parent_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    plan_output_sha256 TEXT NOT NULL DEFAULT '',
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    protected_auth_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(mission_id, node_id, attempt_no, version_no)
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidates_mission
    ON workflow_candidates(mission_id, node_id, version_no DESC);

CREATE INDEX IF NOT EXISTS idx_workflow_candidates_status
    ON workflow_candidates(mission_id, status);

CREATE TABLE IF NOT EXISTS project_notes (
    common_dir TEXT PRIMARY KEY,
    notes_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_inputs (
    mission_id TEXT PRIMARY KEY REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    files_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_requirements (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    request TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_requirements ON workflow_requirements(mission_id, seq);

CREATE TABLE IF NOT EXISTS workflow_web_checks (
    candidate_id TEXT PRIMARY KEY REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    head_sha TEXT NOT NULL,
    gates_sha TEXT NOT NULL,
    report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_candidate_gates (
    gate_evidence_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    gate_id TEXT NOT NULL,
    gate_index INTEGER NOT NULL DEFAULT 0,
    argv_json TEXT NOT NULL DEFAULT '[]',
    argv_sha256 TEXT NOT NULL DEFAULT '',
    gate_commands_sha256 TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    exit_code INTEGER NOT NULL,
    sandbox_backend TEXT NOT NULL,
    sandbox_enforced INTEGER NOT NULL,
    network_policy TEXT NOT NULL,
    network_isolated INTEGER NOT NULL DEFAULT 0,
    worktree_clean_after INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidate_gates_cand
    ON workflow_candidate_gates(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_candidate_reviews (
    evidence_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    receipt_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    binding_snapshot_sha256 TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    target_head_sha_at_review TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    gate_commands_sha256 TEXT NOT NULL,
    gate_receipt_ids_sha256 TEXT NOT NULL,
    reviewer_provider TEXT NOT NULL,
    reviewer_model TEXT NOT NULL,
    reviewer_spec_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    full_diff_reviewed INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidate_reviews_cand
    ON workflow_candidate_reviews(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_merge_authorizations (
    approval_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    owner_generation INTEGER NOT NULL,
    receipt_id TEXT NOT NULL,
    binding_snapshot_sha256 TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    candidate_ref TEXT NOT NULL,
    reviewed_candidate_sha TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    old_target_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    gate_receipt_ids_sha256 TEXT NOT NULL,
    expected_merge_commit_oid TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'authorized',
    cas_failed_explicitly INTEGER NOT NULL DEFAULT 0,
    worktree_sync_status TEXT NOT NULL DEFAULT 'pending',
    merged_commit_sha TEXT,
    revoked_reason TEXT NOT NULL DEFAULT '',
    policy_id TEXT,
    policy_version_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_merges_cand
    ON workflow_merge_authorizations(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS node_telemetry (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    owner_generation INTEGER NOT NULL,
    scope_kind TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    candidate_id TEXT NOT NULL DEFAULT '',
    attempt_no INTEGER NOT NULL DEFAULT 1,
    provider TEXT NOT NULL DEFAULT '',
    native_model TEXT NOT NULL DEFAULT '',
    reasoning_level TEXT NOT NULL DEFAULT '',
    native_session_id TEXT NOT NULL DEFAULT '',
    native_turn_id TEXT NOT NULL DEFAULT '',
    duration_s REAL NOT NULL DEFAULT 0.0,
    usage_observation TEXT NOT NULL DEFAULT 'unknown',
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    total_tokens INTEGER,
    context_window INTEGER,
    estimation_basis TEXT NOT NULL DEFAULT '',
    rate_limited INTEGER NOT NULL DEFAULT 0,
    error_category TEXT NOT NULL DEFAULT '',
    human_intervention_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_node_telemetry_mission
    ON node_telemetry(mission_id, created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_node_telemetry_native_turn
    ON node_telemetry(mission_id, scope_kind, node_id, candidate_id, attempt_no, provider, native_session_id, native_turn_id)
    WHERE native_session_id <> '' AND native_turn_id <> '';

CREATE TABLE IF NOT EXISTS budget_reservations (
    reservation_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    owner_generation INTEGER NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    candidate_id TEXT NOT NULL DEFAULT '',
    attempt_no INTEGER NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    native_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'reserved',
    estimated_tokens INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(mission_id, owner_generation, scope_key, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_budget_reservations_mission
    ON budget_reservations(mission_id, status);

CREATE TABLE IF NOT EXISTS provider_quota_snapshots (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    limit_id TEXT NOT NULL DEFAULT '',
    plan_type TEXT NOT NULL DEFAULT '',
    primary_used_percent INTEGER,
    primary_window_mins INTEGER,
    primary_resets_at INTEGER,
    secondary_used_percent INTEGER,
    secondary_window_mins INTEGER,
    secondary_resets_at INTEGER,
    ordinary_usage_allowed INTEGER,
    rate_limit_reached_type TEXT NOT NULL DEFAULT '',
    cooldown_until_epoch_s REAL,
    observation TEXT NOT NULL DEFAULT 'unknown',
    raw_sanitized_json TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_provider_quota_latest
    ON provider_quota_snapshots(provider, limit_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS project_policies (
    policy_id TEXT PRIMARY KEY,
    repo_common_dir_sha256 TEXT NOT NULL,
    policy_version_sha256 TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    allowed_write_globs_json TEXT NOT NULL DEFAULT '[]',
    allowed_command_prefixes_json TEXT NOT NULL DEFAULT '[]',
    frozen_gate_commands_json TEXT NOT NULL DEFAULT '[]',
    frozen_gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    max_calls_per_mission INTEGER NOT NULL DEFAULT 16,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    allow_network INTEGER NOT NULL DEFAULT 0 CHECK (allow_network = 0),
    auto_merge_local INTEGER NOT NULL DEFAULT 0,
    signed_by_human INTEGER NOT NULL DEFAULT 1,
    signed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_project_policies_repo
    ON project_policies(repo_common_dir_sha256, signed_at DESC);
