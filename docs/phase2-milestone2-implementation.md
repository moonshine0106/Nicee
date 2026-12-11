# Nice Phase 2（Milestone 2：并行队列 P0/P1 收口 + 受控并发调度与显式变基）实现与复审整改说明

> **仓库目录**：`<workspace>/nice`（独立 Git 仓库，`main` 分支，Milestone 1 基线 `98638c7`，前序提交 `5e377b7` -> `eac1f18` -> `bafe7b9` -> `c166ba2`）  
> **交付范围**：三处 P0 阻塞终版关闭 + 三处 P1 边界终版收口 + 基于 SQLite WAL 的受控并行队列调度器（`BatchScheduler`，默认 `max_workers=2`）+ 显式 `rebase_candidate()` + Neon 拆解与显式队列统一入口 + `nice queue` / `nice rebase` CLI  
> **依赖清单**：**0 个第三方运行时依赖**（100% Python `3.13.13` 标准库）

---

## 1. 对照 Sol 审查 `5e377b7` 与 `eac1f18` 提出的 3 条 P0 阻塞与 3 条 P1 收口关闭表

| 编号 | Sol 审查发现 | 整改实现与精确代码位置 | 自动化回归证据 |
| --- | --- | --- | --- |
| **P0-1** | ① Neon 入队丢失父任务安全约束（`AUDIT` / 高风险 / 受保护路径父任务生成了 `implement / low / []` 子任务）；② CLI / `TaskPlanValidator` 路径漏保护 `PLAN` / `RESEARCH`，可被 Neon 回包降级为可写 `implement` | ① `nice/core/intake.py` `TaskPlanValidator.validate_and_normalize()` 将 `_PROTECTED_KINDS` 扩展至 `{AUDIT, REVIEW, DEBUG_HARD, PLAN, RESEARCH}`，凡基线属于只读/高关键类型，顶层 `kind` 与每个 `subtasks[i]["kind"]` 强制保留原 `baseline.kind`；② `nice/core/scheduler.py` `enqueue_neon_spec()` 严格向下继承父只读 `kind`、`risk_level = max_risk(...)` 与全部受保护路径 | `test_p0_1_neon_subtask_enqueue_inherits_parent_readonly_kind_risk_and_protected_paths` + `test_p0_1_plan_and_research_through_neon_validator_cannot_downgrade_to_writable_implement` |
| **P0-2** | `MERGED` 未绑定批次目标分支（合入 `alternate` 后仍放行 `main` 批次下游）；下游 C 启动基线未校验含 A 合并提交 | ① `nice/core/store.py` `finalize_merge_atomic()` 限定仅当合并 `target_branch == batches.target_branch` 时才置对应 `queue_items.status = 'merged'`（若合入其他分支则保持阻塞并标 `AWAITING_ACTION`）；② `nice/runner.py` `execute_task(..., required_ancestor_shas=...)` 与 `nice/core/scheduler.py` 在构造好 `base_commit_sha` 后、建任务和启动智能体前强制校验 `is_commit_ancestor_of_commit(repo, dep_merged_sha, base_commit_sha)` | `test_p0_2_alternate_branch_merge_does_not_unblock_main_batch_and_c_checks_a_ancestor`（`eac1f18` 已通过 Sol 复核） |
| **P0-3** | Worker 崩溃在 `execute_task()` 返回前会永久占用并发名额，且执行前未绑定任务导致半途异常丢副作用证据 | ① Schema v6 新增 `queue_items.owner_pid` 与 `owner_create_time_ns`；`claim_runnable_queue_items()` 同事务持久化记录所有者身份并在计数前就地回收死锁槽位；② `recover_orphaned_state()` 直接扫描 `queue_items WHERE status='running'` 并按 `(owner_pid, owner_create_time_ns)` 回收死进程占位；③ `execute_task(..., on_task_created=...)` 在 `create_task()` 后、启动 `run` 与模型回合**之前**立即绑定 `task_id` 与 `base_commit_sha` | `test_p0_3_dead_worker_reclaims_queue_slot_and_prebinds_task_preserving_side_effects`（`eac1f18` 已通过 Sol 复核） |
| **P1-1** | 嵌套 `.git` 仓库或 Git 根目录探测失败时，目录锁可能裂成两把锁 | `nice/core/workspace.py` `normalize_directory_lock_path()` + `nice/core/store.py` `_normalize_lock_key_locked()` 优先按 SQLite 已登记托管 `managed_worktrees.worktree_path` 归并前缀（worktree 内嵌套 `.git` 仓库仍共用同一锁键），`git rev-parse` 失败时向上扫描 `.git` 标记兜底；支持 `nice-lock://` 逻辑锁键 | `test_p1_nested_git_repo_in_managed_worktree_and_stale_recovery_head_check_and_preapproval_invalidation`（`eac1f18` 已通过 Sol 复核） |
| **P1-2** | 崩溃恢复若目标分支在初步核对后或 `read-tree` 期间前进，仍可能按历史合并 SHA 覆盖索引与工作区；反向 `read-tree` 或其后的状态/未跟踪检查失败时不能误报“已回滚”或掩盖回滚错误 | `nice/core/workspace.py` `sync_post_merge_worktree()` + `_check_clean_commit_state()`：① 在 `git read-tree -m -u` 紧前与紧后连续复核 `target_branch` 最新 SHA；② 若 `read-tree` 期间外部 Git 推进目标分支，则执行反向 `read-tree -m -u <merge_commit_sha> <expected_target_sha>`，并严格检查反向命令退出码为 `0` 且索引/工作区/未跟踪文件与 `expected_target_sha` 一致后才报告 `rolled back stale sync`；③ `_check_clean_commit_state()` 捕获 `_list_untracked_outside_nice()` 等校验异常并合并进同一条 `rollback ... FAILED` 诊断，避免 `ls-files` 返回 `128` 时覆盖反向 `read-tree` 失败详情 | `test_p1_2_3_stale_sync_after_target_advance_preapproval_invalidation_and_streaming_auto_merge` + `test_p1_2_sync_post_merge_worktree_rejects_ref_advance_before_and_during_read_tree`（含 Case C `.git/index.lock` 与 Case D 索引损坏双 128 故障注入） |
| **P1-3** | ① 两 CLI 缺持久化跨进程合并队列锁；② `queue run --auto-merge` 等整批才消费就绪项；③ 审批前目标漂移旧回执未失效；④ 跨 CLI 合并锁冲突时异常传播会取消已领取的在途 worker 并遗留 `RUNNING` 占位 | ① `process_ready_merges(..., defer_on_lock_conflict=...)` 持跨 CLI 持久化 `nice-lock://merge-queue/<batch_id>` 写锁；② `run_batch()` 流式消费时传入 `defer_on_lock_conflict=True`，锁忙仅推迟合并而不抛异常中断事件循环或取消已领取的在途 worker；③ `_run_claimed_worker()` 增加 `CancelledError` 兜底释放 `RUNNING` 槽位为 `CANCELLED`；④ `request_merge_approval()` 校验失效时同事务作废旧 `ReviewReceipt` | `test_p1_2_3_stale_sync_after_target_advance_preapproval_invalidation_and_streaming_auto_merge` + `test_p1_3_merge_lock_contention_defers_merge_without_cancelling_active_worker` |

---

## 2. 核心闭环与命令

- **P1 边界（`98638c7..5e377b7` 已验证）**：worktree 根与子目录共锁/两棵独立 worktree 并行、仅确认当前 HEAD 进入目标分支历史后才回收、ref 更新后同步工作区前崩溃遇本地改动即停且干净后安全续跑、显式变基冲突自动 `rebase --abort`。
- **CLI**：`nice rebase <task_id> [--branch main]`、`nice queue enqueue|run|merge|list`。
- **全量回归**（`python -m unittest discover -s tests -v`）：**67/67 全部通过**（`Ran 73 tests in 236.291s, OK (skipped=6)`，含 41 项 Phase 1 + 11 项 Milestone 1 + 15 项 Milestone 2 专项测试，6 项未启用真模型 Live E2E 按设计跳过）。
