# Nice Phase 2（Milestone 1 及核心协作闭环）实现说明与复审整改对照表

> **仓库目录**：`<workspace>/nice`（独立 Git 仓库，`main` 分支，Phase 1 基线 `2bb789f`，前序提交 `319b292` → `ca8ef39` → `ef6ac8b`）  
> **交付范围**：Phase 2 单任务多智能体协作闭环（托管 worktree → 禁用 hooks 候选提交 → fail-closed 沙箱与 `ActiveStore` 断网质量闸门 → 完整 diff `HandoffPacket` → 只读 `Sol` 正式审查与持久化 `ReviewReceipt` → 含告警双 SHA 人工审批 → 原子 `update-ref` 合并与崩溃恢复 → 实时祖先校验安全回收）+ 全链路持久化目录级读写锁（多读单写）  
> **依赖清单**：**0 个第三方运行时依赖**（100% Python `3.13.13` 标准库）

---

## 1. 对照 Sol 复审 `ef6ac8b` 最后 2 条收口对照表（P0-1 / P0-2 / P1-1~P1-3 均已通过）

| 编号 | Sol 审查发现 | 整改实现与精确代码位置 | 自动化回归证据 |
| --- | --- | --- | --- |
| **P0-1** | *(已通过)* `controlled_merge()` 原子双 SHA 更新 | `nice/core/workspace.py` `controlled_merge()`：`git merge-tree --write-tree` → `git commit-tree` → 纯 LF 单事务 `git update-ref --stdin`（`verify` 候选引用 + 按旧值 `update` 目标引用）→ `git read-tree -m -u` 同步 | `test_p0_1_dual_sha_drift_and_atomic_ref_transaction_rejects_external_race` |
| **P0-2** | *(已通过)* `ActiveStore` 生效策略 + 严格启用值判断 + 禁用 Git hooks | `nice/core/quality_gate.py` `_probe_windows_firewall_isolation()` 查询 `-PolicyStore ActiveStore` + `_parse_firewall_enabled_strict()` 拒绝 `NotConfigured`/`2`；审批提示带全告警；Git 包装器统一禁用 `core.hooksPath` | `test_p0_2_network_isolation_fail_closed_warnings_in_merge_prompt_and_git_hooks_disabled`、`test_p0_2_real_windows_codex_sandbox_proves_child_started_and_ntfs_blocked_writes` |
| **P0-3** | 截断 diff 审阅仍允许子串匹配 SHA、字符数兜底放行与逐文件子串累加 | ① `nice/runner.py` `_parse_exact_git_diff_argv()` + `_is_exact_full_git_diff_command()` 严格按精确 argv 校验非串联/非重定向/非过滤/非摘要的 `git [--no-pager] diff [--no-color] <base_sha> <head_sha>`（或 `<base_sha>..<head_sha>`）；② `_verify_fixed_sha_full_diff_read()` **彻底移除**字符数兜底与逐文件子串分支，仅当退出码为 `0`、`status="completed"`、`output_truncated=False` 且归一化完整输出的 `output_sha256 == diff_bundle.diff_sha256`（且 `output_chars == diff_bundle.diff_total_chars`）才放行 | `test_p0_3_diff_failure_blocks_review_and_truncated_diff_requires_fixed_sha_inspection`（新增：等长错内容 SHA-256 不匹配拒放 + shell 串联非精确参数拒放 + 真实精确命令完整输出哈希匹配放行） |
| **P0-4** | 沙箱可执行文件解析或进程启动直抛异常时，`run_quality_gates()` 在落盘失败和作废前退出 | ① `nice/core/store.py` 新增单事务 `record_failed_gate_and_invalidate_atomic()`；② `nice/runner.py` `run_quality_gates()` 捕获 `run_gate()` 的全部执行/启动异常，并在同一 SQLite 事务中落盘失败门禁记录（`passed=False, exit_code=-3`）同时作废关联 `ReviewReceipt`、`CommitBoundMergeApproval` 与任务审批状态后再抛出异常；常规失败结果同样走该单事务 | `test_p0_4_plain_sol_resume_cannot_bypass_formal_review_receipt_after_failed_rereview`（新增：模拟沙箱二进制缺失直抛 `FileNotFoundError`，验证失败记录落盘、旧回执与审批单事务作废、合并被拒） |
| **P1-1** | 历史上标过 `merged` 的 worktree 追加新提交后可能被误删，且回收未参与目录锁 | `cleanup_worktree()` 先对 `worktree_path` 与 `repo_root` 加独占写锁、在锁内复核活跃 run 与任务状态，再由 `safe_remove_worktree()` 调用 `git merge-base --is-ancestor <LIVE_HEAD> refs/heads/<target_branch>` 实时核验当前提交是否已进入目标分支历史 | `test_p1_1_worktree_retention_checks_live_commit_ancestry_even_after_earlier_merge_and_uses_locks` |
| **P1-2** | Neon 规划与审查取证未纳入同一目录锁协议，且缺少双 OS 进程目录争用回归 | `plan_task()`（Neon 拆解）与 `build_handoff_and_review()`（全取证+审查+后校验窗口）及 `request_merge_approval()` 统一加持久化 `read` 目录锁；补充双独立 OS 进程争用与 `kill` 后 PID/CreateTime 死锁自动回收回归 | `test_p1_2_neon_planning_and_formal_review_use_directory_lock_plus_two_os_process_contention` |
| **P1-3** | Git 已合并但 SQLite 更新前崩溃会导致重试误判目标漂移 | ① `NiceStore.finalize_merge_atomic()` 将 `merge_approvals` + `managed_worktrees` + `tasks` 合并为单事务提交；② `execute_approved_merge()` 锁内先通过 `find_existing_merge_commit()` 按精确双父提交 `(target_sha, head_sha)` + `Nice-Approval-Id` trailer 识别已落地合并并幂等补齐数据库状态 | `test_p1_3_crash_recovery_reconciles_already_landed_git_merge_idempotently` |

---

## 2. 新增 CLI 闭环命令

- `nice run "<prompt>" --auto-worktree [--base-branch main]`：自动创建托管 linked worktree 并在隔离环境中执行；
- `nice commit <task_id> [-m "..."]`：在禁用 repo hooks 的隔离 worktree 内提交候选改动并返回精确 `head_commit_sha`；
- `nice gate <task_id> --cmd "<test cmd>" [--name unit_tests]`：在真实只读断网沙箱 + Job Object 中运行质量闸门，fail-closed 校验宿主机断网能力与测后 Git 完整性；
- `nice review <task_id>`：生成带完整 diff 哈希的持久化 `HandoffPacket`，派发只读 `Sol` 审查并签发持久化 `ReviewReceipt`；
- `nice merge <task_id> [--approve-only | --execute-approval <mrg_id>]`：校验 `ReviewReceipt` + 展示全部告警 + 双 SHA 人工审批 + 原子 `update-ref` 合并与崩溃幂等恢复；
- `nice worktrees [--cleanup <task_id>]`：查看托管 worktree 列表（只读，不触发孤儿回收）或在独占目录锁 + 实时祖先校验下安全回收已合并干净 worktree。

---

## 3. 宿主机安全边界说明（fail-closed）

- **Windows 防火墙断网依赖**：`codex sandbox` Windows 提权沙箱的断网隔离由 Windows Firewall 规则生效。当宿主机当前活动网络配置文件（如 `Public`）的防火墙处于关闭状态或探测失败时，Nice **默认直接判门禁失败（`passed=False`、`network_isolated=False`、`network_policy != "disabled"`）并阻止进入审查与合并**，绝不把无法保证断网的执行记为通过；仅当显式测试模式放宽时仍如实记录 `network_isolated=False` 并在人工合并审批提示中完整展示告警。

---

## 4. 测试证据

1. **全量离线 + 真实沙箱测试**（`python -m unittest discover -s tests -v`）：**52/52 全部通过**（41 项 Phase 1 回归 + 11 项 Phase 2 闭环/原子双 SHA/P0-1..P0-4/P1-1..P1-3/Schema v4 升级回归；另 6 项真实双 CLI E2E 按环境变量跳过）。
2. **真机双 CLI 里程碑 1 全闭环基线日志**（`test_06`）：见 [09-phase2-milestone1-live-e2e.log](prestudy/sanitized-logs/09-phase2-milestone1-live-e2e.log)。
