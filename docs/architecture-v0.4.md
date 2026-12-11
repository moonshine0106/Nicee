# Nice Studio v0.4.0 架构与工作流规范

> **阅读范围：** 第 1、2、4、5 节记录 v0.4.0 初始桌面架构；第 3 节说明当前存储实现。开发入口见[源码导航](../AGENTS.md)。当前项目策略的撤销何时生效，见 [Phase 4E 授权截止点](phase4e-authorization-cutoff.md)。

---

## 1. DAG 工作流图规范（Format v2）

前后端共享严格 1:1 对齐的校验规则：
- 前端：[desktop/src/shared/workflowGraph.ts](../desktop/src/shared/workflowGraph.ts)
- 后端：[nice/core/workflow_graph.py](../nice/core/workflow_graph.py)

### 1.1 拓扑硬约束
- 必须为非空有向无环图（DAG），拒绝自环、悬空边、重复边与环路。
- 最大节点数：`MAX_WORKFLOW_NODES = 32`；最大边数：`MAX_WORKFLOW_EDGES = 96`。
- 节点说明上限：`MAX_INSTRUCTIONS_CHARS = 2000`。
- 默认最大并行执行数：`max_concurrency = 2`。

### 1.2 节点类型与核心字段

| 字段 | 适用节点 | 可选值 / 说明 |
| --- | --- | --- |
| `kind` | 全部 | `plan`（方案规划）、`execute`（执行/改代码）、`review`（方案或代码评审）、`summarize`（汇聚总结） |
| `model` | 全部 | `{ provider: "antigravity" \| "codex", native_model, reasoning_level }`；推理档位支持 `low` / `medium` / `high` / `xhigh` / `max` / `ultra` |
| `execution_mode` | `execute` | `answer`（只读分析/回答）或 `modify_code`（在隔离 Git worktree 中修改代码并产出 Candidate） |
| `review_target` | `review` | `auto` / `plan` / `candidate_diff` / `review_feedback` |
| `rework_target_node_id` | `review` | 评审打回（`changes_requested`）时自动重做的上游节点 ID（例如默认四阶段模板中 `node_plan_review` 指向 `node_plan`） |
| `max_rework_rounds` | `review` | 自动返工最大轮数：`1`–`5`，默认 `2`；耗尽后以 `REVIEW_REWORK_EXHAUSTED` 暂停等待人工介入；若存在活跃并行兄妹分支则触发 `REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH` 保护 |
| `pause_after_complete` | 全部 | 设为 `true` 时，节点完成后进入 `awaiting_human` 检查点，需人工确认 `continue` / `rework` / `abort`（受 `owner_generation` 代次校验保护） |
| `candidate_source_policy` | `execute` (`modify_code`) | `auto`（自动继承上游候选）/ `base`（直接从目标分支基线开新分支）/ `explicit`（结合 `selected_source_node_ids` 显式指定上游候选） |
| `gate_policy` | `execute` (`modify_code`) | `run`（节点完成后立即执行质量门禁）或 `defer`（暂缓门禁，延后至下游整合或合并前统一运行） |

### 1.3 上下文续传规则
- 当 `execute` 节点位于 `plan -> plan_review -> execute` 链路上时，调度器会自动将上游 `plan` 节点的已批准方案内容透传给 `execute` 节点，同时保留直接父节点的精确来源元数据。
- `summarize` 汇聚节点严格保持直接父节点来源，不跨层混入非直接父节点输出。

---

## 2. 隔离写分支、门禁、审查与合并闭环（L1–L4）

核心实现位于 [nice/core/workflow_candidates.py](../nice/core/workflow_candidates.py) 与 [nice/core/workflow_merge.py](../nice/core/workflow_merge.py)：

1. **隔离 Worktree 与 Candidate 注册（L1）**：
   - `modify_code` 节点在受管目录 `.nice/worktrees/` 中创建独立分支与 worktree，运行期间通过 `verify_isolated_workspace` 防止越界写入。
   - 节点提交变更后注册 `workflow_candidates` 记录，锁定 `target_base_commit_sha`、`candidate_head_sha`、`diff_sha256`、`files_changed`、`protected_paths_touched` 与 `contributing_providers`。
2. **受保护路径二次授权**：
   - 命中 `DEFAULT_PROTECTED_PATH_PATTERNS`（`auth/`、`security/`、`migrations/`、`payment/`、`billing/`、`crypto/`、核心安全模块及 `.github/`）或目标文本含高风险关键词时，强制高风险标记与人工原生确认；目标路径提取严格拒绝绝对路径与 `..` 父目录穿越。
3. **独立沙箱质量门禁（L2）**：
   - `QualityGateRunner` 对固定 `candidate_head_sha` 执行门禁命令，记录退出码、沙箱后端、网络隔离状态与执行后工作区洁净校验，持久化至 `quality_gates` 与 `workflow_candidate_gates`。
4. **独立代码审查回执（L3）**：
   - 强制由未参与当前候选代码贡献的独立审查者执行只读审查；若内联 diff 发生截断，`_verify_fixed_sha_full_diff_read` 要求审查者执行精确固定 SHA `git diff` 且输出 SHA-256 与完整 diff 严格一致。
   - 审查结果绑定 `binding_snapshot_sha256`、`gate_receipt_ids_sha256` 与双 SHA，写入 `review_receipts` 与 `workflow_candidate_reviews`。
5. **显式 Rebase 与双 SHA CAS 原子合并（L4）**：
   - 若目标分支推进导致候选基线落后，支持显式 `rebase_workflow_candidate` 生成新版本候选并使旧门禁/审查回执失效。
   - 最终合并经由 Electron 主进程两阶段原生弹窗确认，校验 `owner_generation`、`receipt_id`、`binding_snapshot_sha256`、`reviewed_candidate_sha`、`old_target_sha`、`diff_sha256`、`gate_receipt_ids_sha256`，以双 ref / 双 SHA 原子事务落地，并对异常中断提供结果对账恢复。

---

## 3. SQLite 持久化（当前实现）

[Worker](../nice/desktop_workflow_worker.py) 的 `derive_authoritative_db_path` 按规范化的 Git common dir 派生数据库路径，因此同一仓库的多个 worktree 共用一个库。[NiceStore](../nice/core/store.py) 的 `_SCHEMA_VERSION` 给出支持的最高版本（当前为 12），`SCHEMA_SQL` 定义完整表结构。

### 打开与升级

- 打开 SQLite 连接前，`NiceStore` 在打开锁保护下用 `probe_sqlite_schema_version_zero_mutation` 读取主库和已提交的 WAL 帧。若有效版本高于支持上限，直接拒绝，不改写主库或 WAL/SHM。见[零修改探针测试](../tests/test_security_invariants.py)。
- 已有 v11 库升级到 v12 时先取得 SQLite 独占锁；若锁竞争阻止升级，返回 `MIGRATION_LOCK_CONTENDED`。在 WAL 模式下先 checkpoint，再用 SQLite backup API 生成包含已提交数据的 `.v11.bak`。迁移 DDL 和 `user_version` 在同一事务内提交，失败则回滚。见 [v11 → v12 迁移测试](../tests/test_phase4e_unattended.py)。

### 按职责查表

| 要查什么 | 对应表 |
| --- | --- |
| 任务、运行代次、冻结图和各节点尝试 | `missions`、`workflow_runs`、`workflow_node_runs` |
| 运行事件、工具审批、隔离工作区 | `mission_events`、`approvals`、`managed_worktrees` |
| 候选提交及其门禁和审查证据 | `workflow_candidates`、`quality_gates`、`workflow_candidate_gates`、`review_receipts`、`workflow_candidate_reviews` |
| 项目策略与合并授权状态 | `project_policies`、`workflow_merge_authorizations` |
| 用量观测、预算预留、提供方配额快照 | `node_telemetry`、`budget_reservations`、`provider_quota_snapshots` |

---

## 4. 安全边界与进程治理

- **Electron 渲染隔离**（[desktop/electron/security.ts](../desktop/electron/security.ts)、[desktop/electron/main.ts](../desktop/electron/main.ts)）：
  - 生产态仅加载 `nice-app://app/`，拒绝路径穿越、非白名单扩展名、外链导航与新窗口；
  - 所有 IPC 均通过 `validateIpcSender` 验证来源窗口、主帧与可信 Origin；渲染层仅持有不透明句柄（`w_` / `m_` / `a_`），不直接暴露本机绝对路径。
- **受控子进程与强制清理**（[desktop/electron/workflowClient.ts](../desktop/electron/workflowClient.ts)、[nice/runtime/job_launcher.py](../nice/runtime/job_launcher.py)）：
  - `resolveTrustedPythonExecutable` 仅从受控位置或显式绝对路径定位 Python，防御 `PATH` 劫持；
  - 打包态硬拦截 `--unsafe-test-db` 与 `NICE_DESKTOP_UNSAFE_TEST_DB`；
  - 正常退出先走 `control_shutdown` 协议，异常时由 Win32 Job Object（`KILL_ON_JOB_CLOSE`）回收整棵进程树，末级兜底以绝对路径 `System32\taskkill.exe` + 3 秒超时确保不会无限阻塞。

---

## 5. Windows x64 便携版构建说明

打包脚本位于 [desktop/scripts/package-win.py](../desktop/scripts/package-win.py)：
- `npm run build:electron` 编译前自动清理 `dist-electron/`，杜绝历史编译产物残留；
- 内嵌经 SHA-256 校验的官方 Python 3.13.17 Embeddable 包（~21.6 MB）；
- 裁剪 Electron `locales/` 仅保留 `zh-CN.pak` 与 `en-US.pak`（`en-US.pak` 作为 Chromium 内置回退包）；
- 收集所有前端运行依赖的完整许可证至 `resources/licenses/`（含 `reicon-react` 上游 `Copyright (c) 2025 REICON` MIT 完整正文；缺少完整许可时 fail-closed 中止打包）；
- 以 `ZIP_DEFLATED compresslevel=9` 输出标准 Windows 原生可解压 ZIP。
