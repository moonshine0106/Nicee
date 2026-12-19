# Nice Studio 0.7.1 架构与工作流规范

> 本文说明当前源码的桌面架构。操作示例见[工作台图解](studio-guide.md)。开发入口见[源码导航](../AGENTS.md)。当前项目策略的撤销何时生效，见 [Phase 4E 授权截止点](phase4e-authorization-cutoff.md)。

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
| `model` | 全部 | `{ provider, native_model, reasoning_level }`。提供方包括 `antigravity`、`codex`、`deepseek_harness`、`opencode` 和 [Claude Code 测试版](claude-code.md)（`claude_code`）。模型与推理档位以 CLI 探测结果为准。 |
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
   - `modify_code` 节点在受管目录中创建独立分支与 worktree（桌面端默认使用任务数据库同级的 `worktrees/` 目录），运行期间通过 `verify_isolated_workspace` 防止越界写入。
   - 节点提交变更后注册 `workflow_candidates` 记录，锁定 `target_base_commit_sha`、`candidate_head_sha`、`diff_sha256`、`files_changed`、`protected_paths_touched` 与 `contributing_providers`。
2. **受保护路径二次授权**：
   - 命中 `DEFAULT_PROTECTED_PATH_PATTERNS`（`auth/`、`security/`、`migrations/`、`payment/`、`billing/`、`crypto/` 和 `.github/`）或目标文本含高风险关键词时，强制高风险标记与人工原生确认；目标路径提取严格拒绝绝对路径与 `..` 父目录穿越。
3. **本地或严格断网质量门禁（L2）**
   - `gate_source` 只决定测试命令来源。新建任务时，空白命令行不计入有效命令。没有有效命令时，由 [auto_gates.py](../nice/core/auto_gates.py) 在候选上探测测试。未找到测试时最多补测一次，`tests_requested` 与代码修复计数 `l2_self_heal_round` 分开保存。代码测试失败时，自动修复次数受验收标准与剩余返工次数限制。环境故障会保留候选。
   - `QualityGateRunner` 对固定 `candidate_head_sha` 执行门禁命令，记录退出码、沙箱后端、网络隔离状态与执行后工作区洁净校验，持久化至 `quality_gates` 与 `workflow_candidate_gates`。
4. **独立代码审查回执（L3）**：
   - 自动合并要求独立完整审阅。超出内联上限时，Codex 使用固定提交范围的只读 Git 命令并核对完整输出。其他独立审阅者逐段接收同一份完整差异，逐段计费，每次必须确认两个提交和当前段的 SHA-256。只有全部通过才会生成完整审阅回执。单提供方的部分审阅仍需人工确认。
   - 审查结果绑定 `binding_snapshot_sha256`、`gate_receipt_ids_sha256` 与双 SHA，写入 `review_receipts` 与 `workflow_candidate_reviews`。
5. **显式 Rebase 与双 SHA CAS 原子合并（L4）**：
   - 若目标分支推进导致候选基线落后，支持显式 `rebase_workflow_candidate` 生成新版本候选并使旧门禁/审查回执失效。
   - 新任务优先按 `delivery_mode` 冻结交付方式。只有 `auto_merge` 请求验收后自动合并。`confirm` 等待人工确认，`candidate` 只生成候选，`competition` 要求手动选择方案并确认。未指定时，默认自动路线和按需生成的流程启用 `auto_delivery`。项目签署策略对严格门禁的要求继续生效。
   - 人工合并经由 Electron 主进程在原生弹窗前后校验 `owner_generation`、`receipt_id`、`binding_snapshot_sha256`、`reviewed_candidate_sha`、`old_target_sha`、`diff_sha256`、`gate_receipt_ids_sha256`，以双 ref / 双 SHA 原子事务落地，并对异常中断提供结果对账恢复。

### 验收标准与双方案

[返工规则](../nice/core/rework.py)按 `review_mode` 限制自动返工。下表为上限，实际次数还受节点配置和剩余总次数约束。选择严格验收不会自动打开严格断网，两者分别配置。

| 验收标准 | 审阅打回 | 测试失败修复 | 合计上限 |
| --- | --- | --- | --- |
| 轻量 | 1 | 1 | 2 |
| 标准 | 2 | 2 | 3 |
| 严格 | 3 | 2 | 4 |

双方案共用规划与方案审阅，再拆成两条实现和终审分支。每个候选各自关联测试、审阅和网页检查记录。选中方案只进入检查，合并仍须核验对应提交的证据。

### 逐项验收与网页交互

1. [候选清单](../nice/core/candidate_acceptance.py)从实现节点当轮保存的输入中提取上游规划要求，再加入截至这轮已交给该节点的追加要求。没有规划条目时使用原始任务目标。这样另一条分支或后续轮次的追加要求不会改写旧版本。
2. [网页预览](../nice/core/web_preview.py)从候选提交读取静态资源，按任务描述选择内置检查。[Electron 交互检查](../desktop/electron/webInteraction.ts)记录键鼠操作前后的运动、画面或配色。缺少可靠观测时保留待验证状态。
3. 新桌面任务要求终审逐项提供依据和核对方法。缺项或结论矛盾会阻止直接通过。补证复用原候选和有效测试。合并前[合并服务](../nice/core/workflow_merge.py)再次检查对应版本的审阅记录。
4. [证据汇总](../nice/core/acceptance.py)区分任务计划、用户要求、模型审阅和浏览器实测。[验收面板](../desktop/src/components/studio/AcceptanceEvidence.tsx)按版本显示清单与交互记录。可用[阅读器示例](acceptance-0.6.md)核对界面。

### 续改、版本对比与累计用量

- [续改预览](../nice/core/iteration.py)根据[历史需求](../nice/core/iteration_requirements.py)、[本轮修改](../nice/core/iteration_changes.py)和[可选流程](../nice/core/iteration_routes.py)计算建议。提交时重新核验预览。选择未合并的候选时，[起点校验](../nice/core/iteration_base.py)会检查来源任务、仓库、候选提交以及它与目标分支的关系。
- 终审证据不足时，[调度器](../nice/core/workflow_scheduler.py)可以安排只读补证，复用在同一提交上仍有效的测试。定向修复会产生新的候选和验证记录。[返工规则](../nice/core/rework.py)限制预算和重复尝试。
- [版本对比](../nice/core/version_compare.py)先核验两端的任务和提交，再列出文件变化。[桌面端](../desktop/src/components/studio/VersionComparison.tsx)按版本显示截图和需求差异。
- [任务账单](../nice/core/store.py)按本轮、来源任务链、同一 Git 仓库分别统计。新分支不会改写来源链的记录。其他分支和独立规划会计入整个项目。详见[六轮示例](iteration-0.7.md#用六轮骑行示例核对版本和用量)。

### 候选审阅超时与恢复

[审阅时限计算](../nice/core/workflow_candidates.py) 适用于候选差异审阅。默认每轮 5 分钟，`high` 或 `xhigh` 增加 3 分钟。差异每满 2 万字符增加 1 分钟，最多增加 4 分钟。首次超时后重试一次，重试额外增加 3 分钟，默认单轮上限为 15 分钟。分段审阅按模型轮次计时。

- **工作流内的审阅**由[调度器](../nice/core/workflow_scheduler.py)负责。首次超时后，同一审阅节点回到 `ready`，保留候选，重新检查测试凭据和调用预算。不会重复执行写代码的节点，也不占用代码返工轮次。
- **再次超时**时，节点进入 `awaiting_human`，任务以 `REVIEW_TIMEOUT` 暂停。点击「继续审阅」会重新核验并调度审阅。只有有效审阅通过后才可能合并。
- **手动审阅**由[桌面 Worker](../nice/desktop_workflow_worker.py)单独处理，也最多自动重试一次。手动复审通过只会生成审阅记录。合并成功后，[存储层](../nice/core/store.py)核对候选提交、审阅回执和任务代次。若超时的终审是唯一未完成节点且没有下游，系统会追加一条已完成的审阅记录，同步任务和工作流状态，并保留原超时记录。旧版已失败任务也可按这些条件修正。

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
| 项目记录、任务附件和追加要求 | `project_notes`、`workflow_inputs`、`workflow_requirements` |
| 候选的网页检查报告、提交与门禁摘要 | `workflow_web_checks` |
| 项目策略与合并授权状态 | `project_policies`、`workflow_merge_authorizations` |
| 用量观测、预算预留、提供方配额快照 | `node_telemetry`、`budget_reservations`、`provider_quota_snapshots` |

---

## 4. 安全边界与进程治理

桌面端先完成绑定，再后台探测模型，扫描期间仍可输入目标、查历史和处理审批。用户可以先提交启动请求。只有当前工作区的探测成功并发现可用模型后，界面才会提交等待中的任务。取消或编辑目标会清除启动请求。模型探测与按需规划共用一个后台请求位置，避免阻塞控制消息。停止任务前在 SQLite 写事务核对运行代次。退出与切换项目只撤销本实例持有的对应代次审批。

任务详情在同一 SQLite 读事务中取出摘要、节点、审批和候选，释放事务后再检查消息大小。日常推送和 `get_mission_detail` 只展示当前审批及最近未答复的提示。完整审批记录保存在数据库中。旧接口 `get_mission` 仍可返回历史，超出消息预算时省略历史并标记 `approvals_truncated`。

调度器由 `_try_auto_delivery` 统一选择交付候选。默认路线确认最后一个暂停点后，如果候选已就绪，调度器复用测试与终审回执，重新检查合并条件。用户打回和模型打回都沿用原有补测记录和修复次数。补测和修复共用一次 SQLite 事务记录上一轮失败并创建下一轮尝试，事务失败时两项一起回滚。

默认任务在原窗口重跑门禁时，Worker 只对仍在等待同一候选、同一提交和同一次尝试的测试阻塞节点继续调度。沿用检查点的代次和测试凭据校验。用户设置的执行后暂停点、旧任务、自定义流程和签署策略任务仍需手动继续。

Worker 的预览和规划入口共用模型目录、额度读取与测试参数解析。按需生成和直接按需启动共用规划调用及计费逻辑。调度器复用冻结的任务配置，涉及项目策略时仍实时检查撤销、到期和调用额度。桌面运行页由 `useWorkflowActions.ts` 统一处理候选操作、检查点和恢复请求，防止重复点击。

### 桌面显示与项目目录

- [模型目录](../desktop/src/state/missionState.ts)区分未绑定、扫描中、CLI 未安装、需登录、扫描失败和未检测到。预设保留的模型名不能证明本机已经检测到该模型。
- [发言整理](../desktop/src/shared/modelSpeech.ts)按节点、尝试和模型拼接流式分片，过滤结构化协议内容，再交给 [ModelSpeechFeed](../desktop/src/components/studio/ModelSpeechFeed.tsx) 渲染 Markdown。「协作动态」和「模型发言」共用这条路径，历史记录无需迁移。原始 HTML 以文本显示，链接和图片只展示标签或说明。
- [任务运行页](../desktop/src/components/studio/WorkflowRunView.tsx)默认选中最近的有效候选，用户也能切换版本。审阅结果优先展示具体问题和修改建议。出现已合并候选后，页面显示「打开工作目录」。主进程通过 `nice:open-workspace` 接收工作区句柄，查找绑定的仓库根目录，再调用 `shell.openPath`，避免打开隔离工作树。

### 进程与窗口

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
- 收集前端运行依赖的许可证至 `resources/licenses/`（含 `markdown-to-jsx` 和 `reicon-react` 上游 `Copyright (c) 2025 REICON` MIT 完整正文；缺少完整许可时 fail-closed 中止打包）；
- 以 `ZIP_DEFLATED compresslevel=9` 输出标准 Windows 原生可解压 ZIP。
