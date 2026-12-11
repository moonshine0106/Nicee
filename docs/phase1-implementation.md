# Nice Phase 1 实现说明、终审整改对照与测试证据

> **仓库目录**：`<workspace>/nice`（独立 Git 仓库，`main` 分支）  
> **交付范围**：Phase 1 终审准入版（完整关闭针对 `4070ce9`、`0495317` 及 `ab3e62e` 的全部 P0 阻塞与 P1 建议项）  
> **依赖清单**：**0 个第三方运行时依赖**（100% Python `3.13.13` 标准库）

---

## 1. 针对 `ab3e62e` 与 `7195dd8` 复审意见的逐项闭环对照表

### P0 阻塞项（全部闭环并补齐硬核回归）

| 编号 | 复审指出的残余缺口 | 本轮最终整改与代码位置 | 离线 + 真机回归证据 |
| --- | --- | --- | --- |
| **P0-1** | ① 退出前未证明落盘；② 从 `0495317` 原地升级跳过补标 | `on_side_effect_sync` 同步写 SQLite WAL；`PRAGMA user_version = 2` 同事务补标历史异常 run | `test_real_disk_file_edit_then_instant_crash_persists_before_exit_and_blocks_replay`、`test_upgrade_in_place_from_0495317_schema_backfills_uncertain_side_effects` |
| **P0-2** | 双 CLI 争用、原子状态流、Win32 访问受限误杀、孤儿回收后任务状态滞留 `RUNNING` | `claim_and_start_run()` 锁内读取并原子写；`finish_run(..., task_updates=...)` 带 `current_run_id` 守卫；`_query_windows_process_identity()` 权限受限保守判存活；`recover_orphaned_state()` 同事务同步把孤儿对应 `tasks` 从 `RUNNING`/`WAITING_APPROVAL` 置 `FAILED` | `test_two_real_cli_resume_processes_contending_with_zero_write_on_loss`、`test_stale_finish_run_cannot_overwrite_newer_run_task_state`、`test_inaccessible_live_windows_process_is_not_falsely_reaped`、`test_recover_orphaned_state_only_reaps_dead_owners_and_their_approvals` |
| **P0-3** | 跨 `resume` 工作区根持久化 + 锁内首次补绑定未重验 | `tasks` 持久化 `expected_repo_root` / `managed_worktree_root`；`_prepare_in_lock` 返回锁内最新根，若与锁外不同则在 `_execute_claimed_run` 用最新根重新校验 `verify_isolated_workspace` 并透传 `open_session` | `test_persisted_repo_and_worktree_roots_enforced_across_resume_without_cli_flags`、`test_acp_pre_prompt_reverification_catches_branch_switch_mid_session` |
| **P0-4** | 非 Sol/散文判词放行、JSON 重复 `verdict` 键、`blocking_issues`/`approved` 畸形类型、带正文混合判词（如「建议暂缓合并」）、残缺输出（原 P1-3） | ① 路由器禁止 `AUDIT`/`REVIEW` 失败转派 `Neon`；② `needs_review=True` 仅在 `is_sol_review_turn and not turn_res.output_incomplete and _is_explicit_sol_review_pass(turn_res.text)` 时转 `COMPLETED`；③ `_parse_structured_sol_verdict()` 彻底放弃有限否定词表，将自动放行严格限定为**独立纯结构化判词**：纯白名单 JSON（仅允许 `{verdict, approved, blocking_issues}`，禁重复键与额外正文键，强校验类型）或无任何附带正文的独立单行 `VERDICT: REVIEW_PASS`；任何带正文的混合输出（如「建议暂缓合并\nVERDICT: REVIEW_PASS」）一律保留 `AWAITING_SOL_REVIEW`；④ `TurnResult.output_incomplete` 在本回合发生队列丢弃或排空超时时置 `True`（`flush_notifications(..., baseline_drops=...)` 按回合精准计数） | `test_sol_review_gate_blocks_non_sol_and_unstructured_verdicts_and_requires_structured_pass`（覆盖 Neon `PLAN`、Sol `PLAN`、JSON 重复键、额外正文键、畸形 `blocking_issues`/`approved`、「建议暂缓合并\nVERDICT: REVIEW_PASS」混合输出、4300 洪峰残缺输出、`consecutive_failures=3` 不转 Neon，及纯独立 `VERDICT: REVIEW_PASS` / 纯白名单 JSON 放行） |
| **P0-5** | Codex 缺失或 `null` 的必填回执字段；运行中识别漂移后在 `await on_event`、`await _record_side_effect` 或等待 `_write_lock` 窗口仍可能进入审批或写出允许回复 | ① `CodexAdapter._verify_thread_response()` 与 `_validate_sandbox_policy()` 强制要求 `approvalsReviewer == "user"`（禁缺失/`null`）、必填 `cwd`、以及完整 `SandboxPolicy` 必填深度字段；② `CodexAdapter._on_server_request()` 与 `AntigravityAdapter._on_server_request()` 在 `on_event` 之前、`on_event` 之后、`on_approval` 之后、`_record_side_effect` 之后四点复查漂移；③ `JsonRpcStdioTransport.send_response()` 新增同步 `server_response_guard` 钩子，**直接在 `_write_lock` 锁内、`stdin.write()` 字节写出前的零 `await` 临界区**复核漂移并同步改写为拒绝/取消，彻底消除写前竞态 | `test_codex_fail_closed_deep_sandbox_nested_drift_queue_flood_and_special_perms`、`test_drift_during_on_event_and_under_write_lock_never_emits_allow_on_codex_or_acp`（覆盖 `await on_event` 期间漂移、`await on_side_effect` 期间漂移、持有 `_write_lock` 期间漂移，校验 stdin 线流绝无 `accept`/`allow_once`） |
| **P0-6** | ACP 严格 `kind` 与重复 `optionId` | 仅认官方 `kind` 枚举且校验 `optionId` 全集严格唯一，重复或缺失一律 `cancelled` | `ASK_MISSING_KIND_OPTION`、`ASK_DUPLICATE_OPTION_ID` |

### P1 建议项（全部关闭与界定）

| 编号 | 复审指出的细节 | 最终处理与回归证据 |
| --- | --- | --- |
| **P1-1** | Win32 Job Object 边界表述准确性 | 已在第 2 节准确区分 Windows 原生 `PROC_THREAD_ATTRIBUTE_JOB_LIST` 能力与 Python stdlib `CREATE_SUSPENDED` 实现边界。 |
| **P1-2** | Codex `turnId` 未确定前拒审；ACP 底层请求先 `TimeoutError` 时跳过关闭 | `CodexAdapter` 在 `turn_id is None` 拒审；`AntigravityAdapter._abort_and_settle_turn(..., force_close=True)` 在 `req_task.done()` 或底层 `TimeoutError` 时强制 `close()` 销毁未确认停止的原生进程。回归：`UNBOUND_PRE_TURN_APPROVAL`、`HANG_TURN`（断言 `adapter._transport is None`）。 |
| **P1-3** | 队列满保活 `turn/completed` 且残缺输出不得解除审查 | 同步钩子直接驱动 `done_future`；按回合 `baseline_drops` 标记 `output_incomplete=True`，审查闸门对残缺输出强制保留 `AWAITING_SOL_REVIEW`。 |
| **P1-4** | `special` / `glob_pattern` / `network.enabled` 范围检查与终端锁 | `approval.py` 将 `special:*`、`glob:*` 与 `network:enabled` 全部纳入 `workspace_boundary_guard` 自动硬拒绝，使用 `always_allow` broker 实测验证；终端旧读线程未退出时由 `cli_stdin_overlap_guard` 拒绝重叠读 stdin。 |

---

## 2. 安全与运行时边界声明

1. **三层安全责任边界**：
   - 第一防线：原生 OS 沙箱（Codex 受限 `readOnly`/`workspaceWrite` 且禁用 `networkAccess`、强制 `approvalsReviewer="user"` + Antigravity `agy acp --sandbox` AppContainer）。
   - 第二防线：协议级双向审批 + `READ_ONLY` 双层硬拒绝 + 工作区/特殊路径/通配符越权默认自动拒绝 + 模型/沙箱/审批回执 fail-closed 校验与漂移即时熔断。
   - 辅助防线：`approval.py` 高危命令正则仅作风险标注，绝不宣称穷尽拦截所有危险命令。
2. **Win32 Job Object 边界（已准确界定）**：受支持的 Windows 版本提供了进程创建时通过 `CreateProcessW` + `STARTUPINFOEXW` (`PROC_THREAD_ATTRIBUTE_JOB_LIST`) 原子绑定 Job Object 的原生接口；但 Python 标准库 `asyncio.create_subprocess_exec` 未暴露该扩展属性列表。Nice Phase 1 在纯标准库实现下采用 `CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED` 创建挂起进程、完成 `AssignProcessToJobObject` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) 后再 `ResumeThread`，消除子进程先运行并派生后代逃逸 Job 的竞态，同时在 `try/except BaseException` 中清理所有普通启动失败或取消时的挂起子进程。残余的仅是 Nice 进程自身在 `CreateProcessW` 返回后、`AssignProcessToJobObject` 调用前被外部强杀（如 `taskkill /F`）时的 stdlib 层微秒级窗口（子进程处于挂起态不执行指令）。如需进一步消除该窗口，可在后续阶段按需封装直接 `ctypes` 调用 `CreateProcessW` + `STARTUPINFOEXW`。

---

## 3. 测试证据汇总

### 3.1 离线自动化回归测试（`python -m unittest discover -s tests -v`）
- **结果**：**41/41 通过**（另 5 项 Live E2E 按环境变量默认跳过，总计 46 项 `OK`，零模型调用）。
- 覆盖文件：`test_process_job.py` (4)、`test_jsonrpc.py` (5)、`test_store_runs.py` (10)、`test_router_intake.py` (8)、`test_approval.py` (6)、`test_adapters_mock.py` (8)。

### 3.2 真机双 CLI 端到端测试（`NICE_RUN_LIVE_E2E=1 python -m unittest tests/test_e2e_live.py -v`）
- **结果**：**5/5 全部通过**（耗时 `112.918s`，全程在独立临时 Git linked worktree 中运行，且实测验证 `codex 0.173.0` 严格锁定 `approvalsReviewer="user"` 与完整 `SandboxPolicy`）。
- **脱敏原始日志**：[docs/prestudy/sanitized-logs/08-phase1-final-live-e2e.log](prestudy/sanitized-logs/08-phase1-final-live-e2e.log)

---

## 4. Phase 2 范围界定（待本轮准入批准后启动）

- `WorkspaceManager`（自动创建/回收 worktree + 持久化目录读写锁）与 `git status --porcelain` 文件系统级副作用终审兜底；
- `HandoffPacket` 跨智能体交接执行、独立测试质量闸门、绑定 `commit_sha` 的审查与合并审批；
- 针对 `AWAITING_SOL_REVIEW` 的自动/一键派发 `Sol` 交叉审查工作流与 Phase 3 本地 Web 控制台。
