# Nice Studio Phase 4 预研与架构设计：低成本自主软件工程

> 文档类型：现状审计与分阶段实施设计（修订版 v3，已完成 2 轮 Codex `gpt-6.2-sol` 独立审阅并闭合全部 P0/P1 意见；未批准前不进入全量实现）  
> 审计基线：仓库 `https://github.com/moonshine0106/Nicee`，分支 `main`，HEAD `444029ceb238bb2d881879a7b5453107bf0c4865`（2026-12-07），已跟踪工作树干净  
> 约束声明：严格遵守 [AGENTS.md](../AGENTS.md) —— 保持核心后端纯 Python 3.13 标准库（`pyproject.toml` `dependencies = []`），不修改旁侧 `../nice` 参考仓库，不重写现有 DAG 调度器与 L1–L4 交付安全不变量。

---

## 1. 执行摘要与基线修正

### 1.1 核心结论

Nice Studio `v0.4.0` 已具备扎实的**确定性执行与安全交付底座**：统一 DAG 调度器（`WorkflowDagScheduler`）、核心图约束一致的前后端校验器（`workflow_graph.py` / `workflowGraph.ts`）、L1 隔离 worktree 候选管理（`workflow_candidates.py`）、L2 OS 沙箱+防火墙探针+跑后洁净校验质量门禁（`quality_gate.py`）、L3 固定 SHA 完整 diff 校验与回执（`workflow_policy.py`）、L4 双 SHA CAS 原子合并与崩溃对账（`workflow_merge.py`）、SQLite WAL Schema v10 及零修改字节级 WAL 探针（`store.py`），以及 Win32 Job Object 监督进程树（`job_launcher.py` / `process.py`）。

代码级实证审计（并经 Codex 独立交叉验证）暴露了 **5 项直接决定 Phase 4 实施顺序与设计边界的关键事实**：

1. **【P0 现存缺陷】真实 Antigravity 写节点路径存在未暴露的 `TypeError` 与审批护栏缺口**：
   - `nice/core/workflow_scheduler.py` L989–994 在 `_execute_node_with_real_adapter` 中，当 `is_write_node=True` 且使用 `AntigravityAdapter` 时，将 `acp_stage3_guard=True` 与 `declared_protected_paths` 传给 `adapter.open_session(**open_kwargs)`；
   - 但 `AntigravityAdapter.open_session()`（`nice/adapters/antigravity.py` L399–412）**不接受这两个参数**，导致真实写节点开会话即抛 `TypeError`。
   - 实际上，调度器在 L963 已将 `declared_protected_paths` 传给 `ApprovalBroker.handle_mission_request()`（`nice/core/approval.py` L617–619），真正漏传给 Broker 的是 `acp_stage3_guard=True`；同时审计进一步暴露出 `ApprovalBroker` 内部两处安全边界问题（`acp_stage3_guard` 自动放行早于通用 `risk.out_of_workspace` 拦截，且 `evaluate_acp_stage3_write_permission` L388 允许模型声明的 `declared_protected_paths` 绕过写前人工确认）。
   - **根因与启示**：现有 Phase C 写入测试（`test_workflow_phase_c.py`）均通过注入 `node_executor` 或 `mock_mode` 绕过了 `_execute_node_with_real_adapter`。因此 **Phase 4A 必须优先修复上述缺陷并打通“调度器 → 真实适配器 → Mock 协议子进程”的 T1 集成测试**。
2. **【P1 现存缺陷】自定义模型在真实适配器回合前、回合内与审批守卫均会失效**：
   - `workflow_scheduler.py` L893、`codex.py` L661 与 `antigravity.py` L418 已在 `open_session(stage_policy=...)` 放行自定义模型 ID，但 `codex.py` L785（`_verify_thread_lock_before_turn`）与 L972（`_on_priority_notification`），以及 `antigravity.py` L606（`_verify_session_lock_before_turn`）与 L1008（`_is_session_drifted`）仍硬编码比对 `APPROVED_PROFILES[...].native_model`；且 Codex 在漂移通知中会覆写 `_verified_threads[tid]["model"]`。
3. **【P1 协议解析缺口】Codex 0.173.0 原生具备额度与结构化限流协议，现役适配器尚未接入且漏读 `ErrorNotification`**：
   - 经本机 `codex-cli 0.173.0` 静态导出官方协议 Schema（`codex app-server generate-json-schema`，零模型消耗）证实：Codex 原生支持 `account/rateLimits/read`、`account/rateLimits/updated`、`account/usage/read`、`thread/tokenUsage/updated` 及 `ErrorNotification`（含 `willRetry` 与 `error.codexErrorInfo`，覆盖 `rateLimitExceeded`、`usageLimitExceeded`、`sessionBudgetExceeded`、`contextWindowExceeded`、`serverOverloaded` 等）。
   - 现役 `codex.py` L1340–1352 读取顶层 `params.get("message")`，丢失了 `params["error"]["codexErrorInfo"]` 与 `params["willRetry"]`。两家适配器虽已采集 `TurnResult.usage` 与 `duration_s`，但调度器目前完全丢弃。
4. **【架构不变量核实】L3 交付门槛不可绕过，且截断 diff 仅 Codex 可完成正式命令行校验**：
   - `WorkflowCandidateMergeService.validate_candidate_merge_preconditions`（`workflow_merge.py` L129–210）强制要求每一次合并都具备非空 `gate_commands`、通过的 L2 沙箱门禁和绑定固定 SHA 的 L3 `ReviewReceipt`。
   - 跨 Provider 独立审阅仅对 `is_high_risk=True` 强制排除 `contributing_providers`（`workflow_candidates.py` L156–164）；若 diff 截断，DAG 内联审阅会转人工（`workflow_scheduler.py` L2652），候选面板正式审阅仅允许 `codex` 验证完整 diff（`workflow_candidates.py` L945）。
   - 因此 4D Fast Path **不得跳过 L3**，只应通过省去 `plan` + `plan_review` 轮次降低开销，或停在候选阶段等待人工决策。
5. **【会话复用现状】适配器已具备跨进程恢复，但调度器未接入且写节点复用意涵复杂**：
   - `CodexAdapter`（`thread/resume`）与 `AntigravityAdapter`（`session/resume` / `session/load`）均已实现续接，但 `WorkflowDagScheduler` 每次固定 `session_id=None`。由于写节点重跑通常会新建 worktree 且涉及副作用对账，4C 首版应将原生会话复用严格限定在**已干净完成的同节点只读会话**。

### 1.2 验证过的当前仓库基线

| 维度 | 实测基线数据 | 证据来源 |
| --- | --- | --- |
| Git HEAD | `444029ceb238bb2d881879a7b5453107bf0c4865` (`main`, 已跟踪文件干净) | `git rev-parse HEAD` / `git status -sb` |
| Python 后端规模 | `nice/` 共 24 个 `.py` 文件，**21,083 物理行**，零第三方依赖 (`dependencies = []`) | `pyproject.toml`, `nice/` 行数统计 |
| 测试套件规模 | `tests/` 含 7 个测试模块（共 61 项 Python 用例）+ 1 个并发运行器 `run_parallel.py`；另有 Desktop typecheck/unit/smoke | `tests/` AST 扫描、`README.md` |
| 快速基线实测 | 本轮执行 `python tests/run_parallel.py --fast --desktop`：**57 项 Python 用例（`--fast` 排除 `test_adapters_mock` 4 例）+ Desktop typecheck & unit 全通过**（24.86s，零真实模型调用；Codex 审阅阶段为静态只读未复跑） | 本轮执行日志 |
| 本机 Native CLI | `codex-cli 0.173.0`；`agy 1.5.21`（支持 `acp --sandbox`） | `codex --version`, `agy --version` |
| SQLite Schema | `_SCHEMA_VERSION = 10`，12 张现役表，带零修改字节级 WAL 探针；迁移入口为 `_ensure_schema_columns` | `nice/core/store.py` L42、L60–177、L555 |

---

## 2. 能力现状矩阵及源码证据

状态定义：**已实现**（生产路径完整可用且有测试）、**部分实现**（底座存在但未接线/缺关键路径/有缺陷）、**缺失**（尚未实现）、**无法核实**（需有限实测确认上游协议行为）。

| 能力域 | 现状 | 源码与协议证据 | 测试证据 | 缺口与 Phase 4 复用判断 |
| --- | --- | --- | --- | --- |
| DAG 拓扑定义与前后端核心校验 | **已实现** | `nice/core/workflow_graph.py` (`parse_and_validate_workflow_graph`, 32 节点/96 边/返工字段)；`desktop/src/shared/workflowGraph.ts`（核心图约束一致；细微差异如非法 `is_custom` 在 Python 报错、TS 丢弃） | `test_workflow_dag_scheduler.py::test_validator_rejects_cycles_dangling_and_intent_mismatch` | 直接复用；4D 需在其外层叠加确定性策略校验 |
| 确定性 DAG 调度、并发与检查点 | **已实现** | `nice/core/workflow_scheduler.py` (`WorkflowDagScheduler`, `max_concurrency` 1–4, `pause_after_complete`, `confirm_node_checkpoint`) | `test_workflow_dag_scheduler.py` (16 例), `test_workflow_phase_c.py` (15 例) | 直接复用，不重写引擎 |
| 方案自动返工与并行分支保护 | **已实现** | `workflow_scheduler.py` L2759–2939 (`rework_target_node_id`, `max_rework_rounds` 1–5, `_has_started_parallel_siblings`) | `test_c10_unified_four_stage_dag_rework_*`, `test_c11_review_rework_exhausted_*` | 复用主循环；4C 补充收敛检测与增量反馈 |
| L1 隔离 Worktree 与多写分支整合 | **已实现** | `nice/core/workflow_candidates.py` (`provision_write_node_worktree`, `register_committed_candidate`, `resolve_write_conflict`)；`nice/core/workspace.py` (`FrozenGitContext`, `RepoFileLock`) | `test_c3_serial_chaining_*`, `test_security_invariants.py` | 直接复用；冲突时当前暂停人工选择 |
| L2 独立 OS 沙箱质量门禁 | **已实现** | `nice/core/quality_gate.py` (`QualityGateRunner`, `codex sandbox` elevated RO + `_probe_windows_firewall_isolation` + 前后 Git 快照洁净校验) | `test_c2_*`, `test_c9_*` | 直接复用；T1 编排测试与真实 OS 沙箱验收需分列 |
| L3 独立代码审查与固定 SHA 完整 diff 验证 | **已实现** | `workflow_candidates.py` (`run_candidate_review`), `workflow_policy.py` (`_parse_final_review_json`, `_verify_fixed_sha_full_diff_read`), `workflow_scheduler.py` L2631–2756 | `test_inline_review_cannot_certify_truncated_diff`, `test_c4_*` | 严守不变量；4A T1 须覆盖 `run_candidate_review` 真实适配器路径 |
| L4 双 SHA CAS 原子合并与崩溃对账 | **已实现** | `nice/core/workflow_merge.py` (`WorkflowCandidateMergeService`, `execute_candidate_merge`, `reconcile_crash_state`) | `test_c5_*`, `test_c7_*` | 直接复用；4E 自动入口须强制传齐 9 项 `expected_*` 并在 `executing_git` 前复核策略 |
| 工具授权与路径越界防线 | **部分实现** | `nice/core/approval.py` (`ApprovalBroker`, `evaluate_acp_stage3_write_permission`, `assess_approval_risk`)；存在 L793 早于 L817 顺序问题、`declared_protected_paths` 豁免问题及 `workflow_scheduler.py` L989 参数错位 | `test_approval.py` (6 例), `test_group1_acp_stage3_prewrite_guard_*` | **4A P0 优先修复**，测试必须覆 Desktop 默认目录布局 (`db_path.parent/worktrees`) |
| Mock / Replay 测试基础设施 | **部分实现** | `tests/test_adapters_mock.py` 内嵌 `_MOCK_ACP_SERVER` / `_MOCK_CODEX_SERVER`；`workflow_scheduler.py` 支持 `*_custom_argv` 与 `node_executor`；Worker 支持 `--mock-mode` | `test_adapters_mock.py` (4 例，被 `--fast` 跳过) | 4A 优先复用 `*_custom_argv` 与升级后的统一 Mock 服务端打通真实适配器 T1 链路，再按需扩展录制/基准库 |
| 事件流与流式凭据脱敏 | **已实现** | `nice/core/scrubbing.py` (`StreamScrubber` 128-char tail hold, `scrub_secret_text`)；`desktop_workflow_worker.py` 控制/展示双队列 | `test_group4_stream_scrubber_*` | 直接复用；若后续录制真实流须按逻辑流通过 `StreamScrubber` 而非逐帧正则 |
| 用量采集与持久化遥测 | **部分实现** | `codex.py` L1327 (`thread/tokenUsage/updated`), `antigravity.py` L996 (`usage_update`), `base.py` (`TurnResult.usage`)；调度器未消费，`store.py` 无遥测表 | 无专门用量持久化测试 | 4B.1 先交付纯观测落库与去重统计（按 `(threadId, turnId)` 区分 `last` vs `total`） |
| 订阅限流感知与预算治理（BudgetManager） | **缺失** | Codex 0.173.0 Schema 含 `account/rateLimits/read`、`account/rateLimits/updated`、`account/usage/read` 与 `ErrorNotification.codexErrorInfo`，代码未接入 | 无 | 4B.2 在观测稳定后交付可持久化预占状态机、并发退避与软/硬预算准入 |
| Antigravity `usage_update` 精确子字段与限流错误格式 | **无法核实** | `04-three-models-concurrent-probe.log` 仅记录 `usage_events: 2`，未打印 payload；`01-antigravity-headless-and-acp.log` 记录 `_meta.antigravity.tier: true` | 无 | 实测前一律标 `UNKNOWN`；4B 启动前需单独授权 1 次短回合采样 |
| 原生会话跨轮/跨节点复用 | **部分实现** | `codex.py` L715 (`thread/resume`), `antigravity.py` L481 (`session/resume` / `session/load`)；调度器固定 `session_id=None` | `test_adapters_mock.py` 仅测握手 | 4C 首版仅对干净完成的同节点只读会话启用受控复用，并隔离 ACP `session/load` 历史回放 |
| 结构化交接与返工收敛检测 | **部分实现** | `workflow_scheduler.py` `_build_node_prompt` L226–292 与 `_build_rework_sources` L1773 拼接全量原文与 32KB 反馈 | `test_long_fan_in_sources_*` | 4C 补齐结构化交接 schema、增量方案审查与重复阻塞项早停 |
| Native Skills 按需加载 | **缺失** | Codex Schema 含 `skills/list`、`skills/config/write`、`skills/extraRoots/set`；Antigravity CLI 含 `--include-default-customizations` | 无 | 4C 只做白名单摘要引用，不自研 Harness |
| 自主任务分类、模板路由与按需 DAG 生成 | **缺失** | 仅有 `build_default_four_stage_workflow`（`workflow_graph.py` L625）与 `mission-presets.json` | 无 | 4D.1 先交付确定性模板路由；4D.2 再加按需生成 + 启用前确定性策略校验 |
| 项目级预授权与无人值守交付闭环 | **缺失** | 合并强制经 Electron 两阶段弹窗（`main.ts` L875）；无项目策略表与失败自愈循环 | 无 | 4E 须将策略版本/有效期/撤销态直接绑定至工具审批发出前与合并 `executing_git` 前 |
| 进程树治理、SQLite WAL 与崩溃恢复 | **已实现** | `job_launcher.py`、`process.py`、`store.py` (`probe_sqlite_schema_version_zero_mutation`, `_ensure_schema_columns`), `workflow_scheduler.py` (`recover_workflow_run`) | `test_process_job.py`, `test_c1_*`, `test_c6_*`, `test_group4_zero_mutation_*` | 直接复用；4B 迁移须在 `.open.lock` 内用 `sqlite3.Connection.backup()` 做一致性快照 |

---

## 3. 架构方案评估、删减建议与替代方案比较

### 3.1 最小可行架构（纯 stdlib，零新进程/新服务）

保持现有唯一的 `desktop_workflow_worker.py` 进程、唯一的 `WorkflowDagScheduler` 与 `NiceStore` SQLite 数据库，按阶段以最小增量嵌入以下模块：

```text
Existing Desktop UI (React + Electron IPC)
  └── nice/desktop_workflow_worker.py (唯一后端工作进程, 控制/展示双队列)
       ├── [4D] nice/core/workflow_planner.py    (确定性模板路由 + 按需规划生成 + 启用前策略校验)
       ├── [4B] nice/core/budget.py              (BudgetManager: 观测/估计/未知、SQLite 预占状态机、限流冷却)
       ├── [4C] nice/core/handoff.py             (结构化 Handoff 校验、增量返工摘要、收敛检测、Skill 索引)
       ├── [4E] nice/core/project_policy.py      (项目级预授权策略，强制绑定至审批与合并消费点)
       ├── [现有] nice/core/workflow_graph.py    (唯一 DAG 拓扑校验入口)
       ├── [现有] nice/core/workflow_scheduler.py (唯一 DAG 调度器，复用 *_custom_argv + 预算/遥测接入)
       ├── [现有] nice/core/workflow_candidates.py + workflow_merge.py + quality_gate.py + approval.py (L1-L4 不变量)
       ├── [现有+4A/4B] nice/adapters/codex.py + antigravity.py + jsonrpc.py (不可变模型锁、额度/错误解析、直播禁令)
       └── [4A] tests/fakes/ (复用 *_custom_argv 驱动的统一可配置 Mock ACP/Codex 协议服务端 + 合成回放夹具)
```

### 3.2 明确建议删减、修正或延后的设想

| 原提案设想 | 处置建议 | 依据与风险分析 |
| --- | --- | --- |
| **4D Fast Path 跳过 L3 直接交付** | **删减（只省方案轮次，保留 L2+L3 或停在候选）** | `workflow_merge.py` L129–210 强制 L2+L3 回执；跳过方案规划与方案评审已可省 50% 节点调用，保留 L2 + 轻量 L3（或仅产候选待人工确认）不退化安全不变量。 |
| **4B 将估算 token 换算为订阅剩余百分比 / 合并跨池额度** | **删减** | Codex 原生提供窗口 `usedPercent` 与 `ordinaryUsageAllowed` 且禁止从百分比反推恢复；Antigravity 无官方配额读接口，必须诚实标 `UNKNOWN`。 |
| **4A 首版自建通用录制代理与全量 7 仓库重型基准套件** | **收窄后置（先做最小高价值 4A.1）** | 首版优先修 2 个现存 Bug + 复用 `*_custom_argv` 与升级后的合成 Mock 协议服务端覆盖全部 T1 关键故障路径；重型录制器、通用 DSL 与完整 7 任务基准套件放入 4A.2 按需补齐，避免前期过度建设。 |
| **4B 一步到位上预算硬拦截** | **拆为 4B.1 纯观测 → 4B.2 预占与拦截** | 先把 Codex 限流/用量、`TurnResult.usage` 去重入库与 UI 展示跑稳，验证真实数据质量后再打开硬预占拦截与退避，大幅降低误杀风险。 |
| **4E 自动 `git push` 远程推送授权** | **延后至独立安全阶段** | 首版仅做本地目标分支双 SHA CAS 合并闭环，避免不可逆远程副作用与凭据边界外溢。 |
| **4F 运行期动态修改 DAG 拓扑** | **延后至 v0.7+** | `workflow_runs.snapshot_sha256` 深度绑定 L3 `binding_snapshot_sha256` 与 L4 合并授权；远期应采用检查点派生新子 Mission 或只追加版本化子图。 |

---

## 4. 分阶段实施路线、依赖关系与验收标准

```mermaid
flowchart LR
    P4A["Phase 4A (P0)<br/>修现存Bug + 最小T1协议Mock + 零模型门控<br/>v0.4.x"] --> P4B1["Phase 4B.1 (P0)<br/>协议用量/限流纯观测 + Schema v11<br/>v0.5.0-a"]
    P4B1 --> P4B2["Phase 4B.2 (P0)<br/>SQLite 预占状态机 + 退避暂停<br/>v0.5.0"]
    P4B2 --> P4C["Phase 4C (P0)<br/>结构化交接 + 只读会话复用 + 收敛检测<br/>v0.5.x"]
    P4C --> P4D["Phase 4D (P1)<br/>4D.1 确定性模板 → 4D.2 按需DAG+策略校验<br/>v0.6.0"]
    P4B2 --> P4E["Phase 4E (P1)<br/>项目预授权消费点绑定 + 有限自愈 + 本地CAS闭环<br/>v0.6.x"]
    P4D --> P4E
    P4E --> P4F["Phase 4F (P2, 远期)<br/>版本化子图 + 项目队列<br/>v0.7+"]
```

---

## 5. Phase 4A 详细最小实现方案（P0）

### 5.1 定位与分步收窄

为避免首版过度设计，4A 明确分为 **4A.1（必须，P0 近期落地）** 与 **4A.2（按需扩展）**：

- **4A.1（最小可交付核心）**：修复本次审计确认的 2 处现存源码缺陷（含完整审批安全顺序与不可变模型锁）+ 在进程启动入口落实 `NICE_ALLOW_LIVE_MODELS=0` 硬拦截 + 复用现有 `*_custom_argv` 抽离可配置合成 Mock 服务端 + 补齐调度器与 `run_candidate_review` 的 T1 协议集成与故障注入测试 + 独立 T2 显式冒烟脚本。
- **4A.2（后续按需）**：若协议升级频繁或进入 4C 评测前，再补充带 `StreamScrubber` 逻辑流脱敏与白名单字段导出的真实录制工具，以及扩展至全部 7 个固定 Git 基准仓库。

### 5.2 改动文件与接口边界（4A.1）

#### A. 生产代码改动（预计 ~220–300 行，零新增依赖、零 Schema 变更）

1. **`nice/core/approval.py`（修复 P0 审批顺序与受保护路径安全边界）**
   - 在 `ApprovalBroker.handle_mission_request` 中：
     - **先于任何自动放行（包括 `acp_stage3_guard`）执行通用边界硬拒绝**：`read_only_enforce` → `risk.out_of_workspace`（覆盖 `cwd`、`target_paths`、`granted_scope` 中的 `special:`/`glob:`/`network:enabled` 与路径逃逸）→ `acp_stage3_guard` → 人工确认。
     - **收紧 `evaluate_acp_stage3_write_permission`**：移除“仅凭模型方案中的 `declared_protected_paths` 自动豁免受保护路径人工确认”的捷径；命中 `DEFAULT_PROTECTED_PATH_PATTERNS` 一律返回 `prompt_human`（除非调用方传入的是已验证由人工签署确认的受保护路径授权凭证，而非原始模型计划文本）。
   - `forbidden_roots` 规则强化：仅传入**精确敏感文件/子目录**（从 `NiceStore` 实际属性读取 `db_path`、`<db_path>-wal`、`<db_path>-shm`、哈希锁文件 `.nice_db_<hash>.open.lock` 以及独立配置/presets 目录），**严禁传入包含默认 worktree 根 `db_path.parent / "worktrees"` 的父目录**！

2. **`nice/core/workflow_scheduler.py`**
   - **修复 P0 参数错位**：删除 L991–993 错传给 `AntigravityAdapter.open_session` 的 `acp_stage3_guard` 与 `declared_protected_paths`；在 L955 调用 `self.approval_broker.handle_mission_request(...)` 时，当 `is_write_node and provider == Provider.ANTIGRAVITY` 正确传入 `acp_stage3_guard=True` 与精确的 `forbidden_roots`（仅含 DB 文件/侧车与锁文件，不含 `worktrees/`）。
   - **复用现有 `agy_custom_argv` / `codex_custom_argv`**：4A.1 不额外引入多余 `adapter_factory` 抽象（`WorkflowDagScheduler` L537–538 与 `run_candidate_review` L888–889 均已支持 `agy_custom_argv` / `codex_custom_argv`），直接通过真实适配器拉起 Python Mock 子进程覆盖完整 `JsonRpcStdioTransport` 协议栈。

3. **`nice/adapters/codex.py` 与 `nice/adapters/antigravity.py`（修复 P1 不可变自定义模型锁）**
   - 在 `open_session` 完成 `StagePolicySpec`（或默认 `APPROVED_PROFILES`）校验并锁定模型后，在 `_verified_threads[tid]` / `_verified_sessions[sid]` 中写入**独立的不可变键 `expected_model`**（永不被后续漂移事件覆写；无 `stage_policy` 时严格等于 `APPROVED_PROFILES[profile].native_model`）：
     - **Codex**：`_verify_thread_lock_before_turn`（L785）、`_on_priority_notification`（L972–1099）、`_is_thread_drifted`（L1379）统一比对 `verified["expected_model"]`，不再硬编码 `APPROVED_PROFILES[ModelProfileName.SOL].native_model`，也不再拿可被覆写的 `verified["model"]` 当基准。
     - **Antigravity**：`_verify_session_lock_before_turn`（L606）、`_on_priority_notification`（L859–878）、`_is_session_drifted`（L1008）统一比对 `verified["expected"]["model"]`，确保自定义模型在回合前、回合中与审批守卫全链路一致，且一旦发生漂移立即熔断拒审。

4. **`nice/adapters/codex.py` 与 `nice/adapters/antigravity.py`（落地 `NICE_ALLOW_LIVE_MODELS=0` 唯一拦截方案）**
   - **唯一方案（不在公共 `resolve_*_executable` 拦截，以免误伤 L2 真实 `codex sandbox`）**：仅在 `CodexAdapter.start()` 与 `AntigravityAdapter.start()` 组装好最终 `argv` 准备启动子进程前检查 `os.environ.get("NICE_ALLOW_LIVE_MODELS") == "0"`。一旦禁用标志生效，**无论是否传入 `custom_argv`**，都必须验证最终 `argv` 指向受控测试 Mock（即 `Path(argv[0]).resolve() == Path(sys.executable).resolve()` 且调用目标明确位于受控测试模块/路径，拒绝任何指向真实 `agy`/`codex` 二进制或外部任意脚本的 `argv`），否则直接 fail-closed 抛 `ModelPolicyViolationError`。生产桌面端默认不设该环境变量，行为不受影响。

#### B. 测试与基准基础设施（预计 ~750–950 行）

1. **`tests/fakes/mock_servers.py`**（从 `tests/test_adapters_mock.py` 抽离复用并保持原测试兼容）
   - 作为 `python -u -m tests.fakes.mock_servers --protocol {acp|codex} --profile <name>` 通过现有 `agy_custom_argv` / `codex_custom_argv` 启动。
   - **协议严格性**：校验客户端双向 JSON-RPC `id`、Codex `threadId`/`turnId` 与审批响应格式、ACP `sessionId` 与 `optionId`/`outcome` 匹配。
   - **故障注入场景集**：
     - 正常流式分片 + 写隔离 worktree 真实文件 + 完整固定 SHA `git diff` 命令行输出；
     - 自定义模型正常完成 + 自定义模型中途 `model/rerouted` / `config_option_update` 漂移拒审；
     - 工具审批（合法 worktree 文件写入自动放行、越界/special/glob/network 拦截、受保护路径必须转人工）；
     - 异常事件顺序（`turn/completed` 早到、重复 `turn/completed`、错/缺 `turnId`）；
     - 超时挂起、取消、断线 EOF、写节点写前/写后进程崩溃（`os._exit(55)`）；
     - 限流与配额错误（Codex `ErrorNotification(codexErrorInfo="rateLimitExceeded", willRetry=False/True)`、`usageLimitExceeded`、ACP 429 `RpcError`）；
     - 方案评审打回/耗尽与终审拒绝。

2. **`tests/test_workflow_adapter_t1.py`**（核心新增 T1 真实适配器集成套件）
   - `test_acp_write_node_real_adapter_default_desktop_db_layout_and_protected_guard`：使用 **Desktop 默认目录布局**（`worktrees/` 位于 `db_path.parent / "worktrees"`），验证普通 worktree 写入不被 `forbidden_roots` 误杀、越界/special/network 硬拒绝优先于自动放行、受保护路径即便被模型声明仍转人工、DB 文件本身被 `forbidden_roots` 拦截；
   - `test_custom_model_runs_and_aborts_on_mid_turn_drift_both_providers`：验证 Codex 与 Antigravity 自定义模型在 `open_session` → `run_turn` → 审批全流程正常运行，且中途模型漂移立即熔断；
   - `test_four_stage_dag_real_adapters_rework_formal_review_and_cas_merge`：四阶段模板全程走真实双适配器 + `mock_servers.py` 完成 plan → rework → implement → L2 → `run_candidate_review`（覆盖独立正式审阅入口及截断 diff 固定 SHA 校验！）→ L4 CAS 合并；
   - `test_real_adapter_fault_injection_crash_timeout_cancel_and_recovery`：写节点崩溃（`paused_unknown` 对账恢复）、只读节点断线恢复、超时/取消清理、重复/乱序事件幂等断言；
   - `test_live_llm_guard_blocks_real_adapter_spawn_when_disabled`：验证 `NICE_ALLOW_LIVE_MODELS=0` 下无 `custom_argv` 的适配器 `start()` 必抛 `ModelPolicyViolationError`。

3. **`tests/benchmarks/git_tasks.py`**（4A.1 先建 3 个最小固定 SHA 合成 Git 仓库，4A.2 扩至 7 个）
   - 4A.1 首期：`edge_case_bug`（局部 Bug）、`failing_gate_repair`（门禁失败修复）、`parallel_independent_edits`（并行修改汇合）；固定 Git author/committer 时间戳确保初始 SHA 100% 确定，带独立隐藏验收脚本。
   - 4A.2 扩充：`add_unit_tests`、`local_feature`、`cross_module_refactor`、`flawed_plan_rejection`。

4. **`tests/run_parallel.py` 与 `tests/live_smoke.py`**
   - `tests/run_parallel.py` 默认在主进程和所有 worker 初始化器 `_init_worker` 注入 `os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"`（硬性保障 T0/T1 零真实模型调用）；
   - 新增 `--tier t0` / `--tier t1` 过滤入口；
   - 明确区分 **L2 编排验证**（T1 中使用 `unsandboxed_test_only` 验证编排/证据绑定/洁净检查）与 **L2 真实 OS 沙箱验证**（保留现有独立测试与 Windows elevated `codex sandbox` + 防火墙探针验收，不混为一谈）；
   - 新建独立脚本 `tests/live_smoke.py`（不在 `test_*.py` 发现范围内），须显式传 `--allow-live-models` + `NICE_ALLOW_LIVE_MODELS=1` + `--max-turns` + `--max-seconds` 才可运行 T2 真实 CLI 冒烟。

5. **关于真实协议录制的边界（4A.2 可选，不阻塞 4A.1）**
   - 若后续引入真实协议录制用于契约夹具更新：仅允许在 `tests/benchmarks/git_tasks.py` 合成仓库上启用；仅导出白名单协议字段；对流式分片按 `(session_id, stream_id)` 聚合后过 `StreamScrubber` 脱敏，未完成流一律拒绝落盘；静态扫描器拦截任何密钥/用户目录路径；回放服务端校验双向 `id`、回合归属与审批回复结构。

### 5.3 Phase 4A 验收命令

- `python tests/run_parallel.py --fast --desktop`（日常快循环，0 真实模型）
- `python tests/run_parallel.py test_workflow_adapter_t1 -v`（专项 T1 真实适配器协议集成回归，0 真实模型）
- `python tests/run_parallel.py --all`（全量 T0 + T1 + Desktop typecheck/unit/smoke，0 真实模型）

---

## 6. Phase 4B 接口与数据流初步设计（P0）

为降低复杂度与误拦截风险，4B 明确分两步落地：**4B.1（纯观测遥测 + Codex 额度/错误接入 + Schema v11）** → **4B.2（持久化预占状态机 + 限流冷却与预算准入）**。

### 6.1 协议实情盘点：观测值、未知值与待实测假设

#### 1) OpenAI Codex (`codex-cli 0.173.0`, 已从本地静态 JSON Schema 100% 核实)

| 协议入口 | 方向 | 精确关键字段 | 语义与实现硬约束 |
| --- | --- | --- | --- |
| `account/rateLimits/read` | Client → Server RPC | `accountId`, `ordinaryUsageAllowed`, `rateLimits`, `rateLimitsByLimitId` (`limitId`, `limitName`, `planType`, `primary`/`secondary`: `{usedPercent, windowDurationMins, resetsAt}`, `credits`, `rateLimitReachedType`, `spendControlReached`) | **Observed 权威源**。必须核对 `accountId` 与目标 `limitId`；`ordinaryUsageAllowed == null` / `spendControlReached == null` 为未知，**严禁**凭 `usedPercent` 或 `resetsAt` 反推已恢复。 |
| `account/rateLimits/updated` | Server Notification | `rateLimits: RateLimitSnapshot` | **稀疏更新**：按 `limitId` 合并到最近一次 `account/rateLimits/read` 快照，`null` 字段不清空既有观测值；必要时触发一次 `account/rateLimits/read` 全量刷新。 |
| `account/usage/read` | Client → Server RPC | `summary`, `dailyUsageBuckets`, `threadUsage` (`estimatedUsageCreditsMicros`, `nativeUsageUsdMicros`, `groups`) | 任务结束可选对账；`nativeUsageUsdMicros == null` 表示未知而非 0。 |
| `thread/tokenUsage/updated` | Server Notification | `threadId`, `turnId`, `tokenUsage.last` & `.total`: `{inputTokens, cachedInputTokens, cacheWriteInputTokens, outputTokens, reasoningOutputTokens, totalTokens}`, `modelContextWindow` | **必须按 `(threadId, turnId)` 去重并严格区分 `last`（单回合增量）与 `total`（线程累计）**，避免同一回合多次推送导致重复计费或跨回合误累加。 |
| `error` (`ErrorNotification`) | Server Notification | `threadId`, `turnId`, `willRetry: bool`, `error: {message, codexErrorInfo, additionalDetails}` | 修复 `codex.py` L1340 解析：同时提取 `params["error"]["message"]`、`codexErrorInfo` 与 `willRetry`。`willRetry=True` 时仅记观测事件，等待最终 `turn/completed(status="failed")` 或恢复结果，不提前触发外层重试。 |

#### 2) Google Antigravity (`agy 1.5.21` ACP，已于 2026-12-07 完成授权短回合实测核实)

- **`session/update` (`usage_update`)**：实测仅回报上下文窗口占用 `{"sessionUpdate": "usage_update", "used": <int>, "size": <int>}`（如 `size: 1048576`），用于提取 `context_window` 与 `context_used_tokens`，**不是**单回合 token 账单。
- **`session/prompt` 返回体 (`result.usage`)**：实测原生返回完整结构化 token 观测值：
  `{"inputTokens": <int>, "outputTokens": <int>, "cachedReadTokens": <int>, "cachedWriteTokens": <int>, "thoughtTokens": <int>, "totalTokens": <int>}`（直接映射为 `Observed`：`cachedReadTokens → cached_input_tokens`、`cachedWriteTokens → cache_write_tokens`、`thoughtTokens → reasoning_tokens`；仅当上游未返回 `result.usage` 时才标为 `UNKNOWN`）。
- **订阅总配额**：ACP 无 `account/rateLimits/read` 等价 RPC，仍诚实标注为 **`UNKNOWN`**。
- **限流错误**：捕获 `JsonRpcStdioTransport` 抛出的 `RpcError(method, code, message, data)`，按标准 HTTP 429 / `RESOURCE_EXHAUSTED` / `retryAfter` 做保守分类。

### 6.2 三态资源建模（Honesty-First）

```python
class ObservationKind(StrEnum):
    OBSERVED = "observed"    # 原生协议直接回报且未过期
    ESTIMATED = "estimated"  # 基于历史遥测与上下文规模推断，必附 estimation_basis
    UNKNOWN = "unknown"      # 无协议数据、字段为 null、或已过期；严禁当 0 或无限
```

### 6.3 持久化预算预占、限流退避与恢复状态机（4B.2）

#### 1) SQLite Schema v10 → v11（仅新增 3 张表，不改现有 12 张表）

- **`node_telemetry`**：记录每次调用的观测结果（覆盖 DAG 节点与 DAG 外的 `run_candidate_review`）：
  `id`, `mission_id`, `owner_generation`, `scope_kind` (`dag_node`/`candidate_review`), `node_id`, `candidate_id`, `attempt_no`, `provider`, `native_model`, `reasoning_level`, `native_session_id`, `native_turn_id`, `duration_s`, `usage_observation`, `input_tokens`, `cached_input_tokens`, `cache_write_tokens`, `output_tokens`, `reasoning_tokens`, `total_tokens`, `context_window`, `estimation_basis`, `rate_limited`, `error_category`, `human_intervention_reason`, `created_at`（对 Codex 按 `(native_session_id, native_turn_id)` 做幂等更新去重）。
- **`budget_reservations`**（持久化预占与恢复状态机）：
  `reservation_id`, `mission_id`, `owner_generation`, `scope_kind` (`dag_node`/`candidate_review`), `scope_key TEXT NOT NULL`（确定性非空键：DAG 节点为 `f"dag:{node_id}"`，候选终审为 `f"rev:{candidate_id}"`）, `node_id TEXT NOT NULL DEFAULT ''`, `candidate_id TEXT NOT NULL DEFAULT ''`, `attempt_no INTEGER NOT NULL`, `provider`, `native_model`, `status` (`reserved` → `dispatched` → `settled` / `refunded`), `estimated_tokens`, `created_at`, `updated_at`；含 `UNIQUE(mission_id, owner_generation, scope_key, attempt_no)`（全部列均为 `NOT NULL`，根治 SQLite 中 `NULL != NULL` 导致的并发重复插入漏洞）。
- **`provider_quota_snapshots`**：
  `id`, `provider`, `account_id`, `limit_id`, `plan_type`, `primary_used_percent`, `primary_window_mins`, `primary_resets_at`, `secondary_used_percent`, `secondary_window_mins`, `secondary_resets_at`, `ordinary_usage_allowed`, `rate_limit_reached_type`, `cooldown_until_epoch_s`, `observation`, `raw_sanitized_json`, `observed_at`。

#### 2) 严格三阶段预占/派发/结算协议（防止恢复漏扣与超额）

1. **`try_reserve(mission_id, owner_generation, scope_kind, ...)`**（SQLite 事务）：
   - 覆盖 DAG 节点启动前与 `run_candidate_review` 启动前两条统一入口；
   - 校验当前 `owner_generation` 与 `missions.owner_generation` 一致（拒绝旧代次写入）；
   - 检查：目标 `provider` 是否处于 `cooldown_until_epoch_s` 冷却期；若 `ordinary_usage_allowed is False`，**所有节点（含终审）一律暂停**；若非终审节点，检查扣除**针对实际可用独立审阅 Provider 预留的终审槽位**（高风险需扣除与写节点不同源的 Provider；截断 diff 需预留 `codex`）后的剩余调用次数，以及 Codex 软余量阈值（默认可配置 `20%`，即 `usedPercent >= 80%` 时暂停非终审 Codex 调用）；
   - 明确声明：**观测到的 token 上限仅用于下一回合准入控制**，无法在单回合中途强制截断远端生成以保证绝对不超硬 token 上限；
   - 写入 `budget_reservations(status='reserved')`。
2. **`mark_dispatched(reservation_id, owner_generation)`**：
   - 在真正向适配器发送 `turn/start` / `session/prompt` **之前一刻**原子推进 `reserved → dispatched`。
3. **`settle(reservation_id, ...)` / `refund_if_undispatched(reservation_id)`**：
   - 正常结束或失败后写入 `node_telemetry` 并将预占置为 `settled`；
   - 若在发出 RPC 前取消/异常（状态仍为 `reserved`），安全置为 `refunded` 返还额度；
   - **崩溃恢复规则**：`recover_workflow_run` 推进 `owner_generation` 时，仅将旧代次仍停留在 `reserved`（可证明未发出调用）的记录置为 `refunded`；对处于 `dispatched`（已派发但结果未知）的记录**保守置为 `settled` 计入已消耗调用次数**，绝不退回硬预算。

#### 3) 限流退避与暂停安全约束

- **绝不盲目重试写节点**：收到限流最终错误（Codex `turn/completed(status="failed")` 含 `rateLimitExceeded`/`usageLimitExceeded`，或 ACP 429 `RpcError`）后：
  - **仅当确认回合已终结且零写入副作用**（只读节点，或 `not side_effect_observed and not side_effect_uncertain` 且 worktree 快照洁净未变）时，才允许进入受控退避重排；
  - 若写节点副作用未知或工作树已有改动，**严禁自动重试**，必须转现有 `paused_unknown` + `_probe_write_worktree_state` 对账。
- **退避不占并发槽**：等待期间将节点移出 `active_tasks`（释放 `max_concurrency` 槽位）并持久化 `cooldown_until_epoch_s`；`resetsAt` 到点**仅触发一次受控刷新**（如 Codex `account/rateLimits/read`），核对 `accountId` 与 `limitId` 的新观测证据确认放行后才重新入队，绝不凭时钟自动假设已恢复。
- **独立暂停恢复动作（不借用 `confirm_node_checkpoint(continue)`）**：因预算/限流暂停的节点使用专用 `pause_reason="PROVIDER_QUOTA_EXHAUSTED"` 及专用恢复动作（重置为 `ready` 重新过 `try_reserve`，而非 `workflow_scheduler.py` L1995 会直接把节点标为 `completed` 的通用 `continue` 路径）。
- **T1 专项验收必覆**：重复/乱序/错回合 `thread/tokenUsage/updated`、`willRetry=True` vs 最终失败、等待中取消、Worker 重启保留冷却期与 `dispatched` 保守计费。

---

## 7. 后续阶段简要实施计划（4C / 4D / 4E / 4F）

### 7.1 Phase 4C：上下文与协作效率（P0）

- **结构化交接（`nice/core/handoff.py`）**：定义可校验 `HandoffArtifact` v1 JSON（`goal`, `acceptance_criteria`, `key_decisions`, `interface_constraints`, `touched_files_and_symbols`, `open_questions`, `test_evidence`, `target_base_sha`, `candidate_head_sha`, `diff_summary`），存入 `output_json["handoff"]`，下游节点默认消费结构化交接替代全量拼接 `output_text`。
- **受控原生会话复用（首版严格收窄至干净只读会话）**：
  - 由于写节点新 attempt 通常会新建 worktree（`workflow_candidates.py` L529）且涉及磁盘副作用对账，**4C 首版仅允许复用已干净结束（`status="completed"`、零未决副作用）的同节点只读会话**（如 `plan` 返工、`review(plan)`、`execute(answer)`）；前一轮副作用未知时禁止复用、先走对账。
  - **强绑定复用键**：`(repo_common_dir_sha256, mission_id, owner_generation, workflow_snapshot_sha256, node_id, provider, native_model, reasoning_level, permission_mode, target_base_commit_sha)`；若为候选只读审阅则追加 `(candidate_id, candidate_head_sha)`。
  - **恢复后强校验与回放隔离**：`open_session(session_id=...)` 必须显式核对服务端响应中返回的非空 `sessionId` 与请求一致（修正 `antigravity.py` L489 当前在响应缺省 `sessionId` 时静默回填请求 ID 的宽松行为，并补齐缺省 `sessionId` 单测）；对 `AntigravityAdapter` 回落至 `session/load`（`antigravity.py` L483）时，在加载握手期间设置回放隔离标志，丢弃历史重放的 `session/update` 通知，防止污染当前回合文本输出与副作用追踪。任何恢复失败均安全回退为新会话 + 结构化交接。
- **增量方案审查与返工收敛检测**：返工轮次向 `review(plan)` 传入上一版 `blocking_issues`、修订摘要及新完整方案 SHA（终审 `candidate_diff` 仍强制完整固定 SHA diff）；连续两轮规范化阻塞项集合无实质缩减或方案 SHA 未变化时早停并转人工（`REVIEW_REWORK_NON_CONVERGENT`）。
- **Native Skills 按需引用**：读取 Codex `skills/list` 与仓库白名单目录（`.gemini/`、`AGENTS.md`）生成只读摘要索引，单节点注入上限 ≤ 2,000 字符并标明不可信数据边界。

### 7.2 Phase 4D：自主协调与自适应路由（P1）

分两步落地：**4D.1（确定性模板路由，0 规划调用）** → **4D.2（按需单次规划生成 v2 DAG）**。

- **确定性模板（4D.1）**：
  - *Lean（局部低风险）*：`execute(modify_code, hydrogen)` → L2 门禁 → `review(candidate_diff, sol/low-or-medium)`（省去 `plan` + `plan_review`，仍守 L2+L3）；
  - *Standard*：`plan(neon/medium)` → `execute(hydrogen)` → L2 → `review(sol/high)`；
  - *Deep（高风险/架构级/跨模块）*：现有四阶段模板（`plan` → `plan_review(rework)` → `execute` → L2 → `code_review`）。
- **按需 DAG 生成与启用前确定性策略校验（4D.2）**：
  - 统一规划总调用上限：**单次任务规划 + 自动修复总计不超过 2 次只读调用**（1 次生成 + 最多 1 次带错误修复），仍非法则暂停转人工。
  - **新增强制门控 `validate_generated_workflow_policy(graph, mission_goal, repo_context, budget_policy)`**（在冻结 `WorkflowRunRecord` 前执行，弥补纯拓扑校验的盲区）：
    1. 校验写入意图是否获用户授权、全部节点模型与推理档位是否在允许白名单内；
    2. 校验高风险目标或命中受保护路径的所有 `modify_code` 路径上**必须存在跨 Provider 独立方案审阅关卡**；
    3. 校验 `gate_policy="defer"` 不得形成无下游完整门禁的孤岛，且所有可交付路径具备有效 L2 与符合独立性/截断 diff 要求的可用终审 Provider；
    4. 校验候选汇合合法性；运行期若实际 diff 升级为高风险（新触及受保护路径），强制重新触发高风险独立审阅判定；
    5. 任何缺少完整 L2 或 L3 证据的流程只能停留在 `active` 候选阶段，**绝不可标为 `ready_to_merge`**。

### 7.3 Phase 4E：无人值守执行与交付（P1）

- **项目级预授权策略（`nice/core/project_policy.py`）**：按 `repo_common_dir_sha256` 持久化由人工显式签署、带 `policy_version_sha256`、`expires_at` 与 `revoked_at` 的策略（目标分支、允许写路径白名单、**硬性排除 `DEFAULT_PROTECTED_PATH_PATTERNS`**、命令白名单、冻结门禁命令集、预算上限、最大并发、网络禁令、`auto_merge_local: bool`）。模型不可修改策略。
- **策略强绑定至每一个授权消费点（防 TOCTOU 与绕过）**：
  - **工具审批消费点**：在 `ApprovalBroker.handle_mission_request` 实际写出允许回复前（复用 `defer_dispatch_commit` + `io_lock` + 传输层 `_write_lock`），复核 `policy_version_sha256`、未过期、未撤销、路径/命令白名单与当前 `owner_generation`。
  - **自动本地合并消费点**：由受控后端服务统一发起，**强制传齐** `WorkflowCandidateMergeService.execute_candidate_merge` 的全部 9 个 `expected_*` 快照参数（`receipt_id`、`binding_snapshot_sha256`、`target_base_commit_sha`、`candidate_ref`、`reviewed_candidate_sha`、`target_ref`、`old_target_sha`、`diff_sha256`、`gate_receipt_ids_sha256`），并在 `before_executing_git_hook` 完成固定 SHA 实际变更路径核验，随后将策略有效态复核与状态推进合并至**同一个 `BEGIN IMMEDIATE` SQLite 事务**中（扩展 `NiceStore.transition_workflow_merge_authorization` 接受 `require_policy_id`/`require_policy_version_sha256`/`now_iso`）：
    1. 同一事务内原子校验 `project_policies` 版本一致、未过期、未撤销、`auto_merge_local=True`、`missions.owner_generation` 未漂移，并同步将授权从 `authorized` 推进至 `executing_git`（彻底消除 hook 返回与状态推进之间的撤销 TOCTOU 窗口）；
    2. 禁止复用未绑定当前策略版本或先前已存在的陈旧 `authorized` 授权记录；
    3. 固定 SHA 下 `list_commit_diff_changes_nul` 的**全部实际变更路径**均命中策略白名单且零命中 `DEFAULT_PROTECTED_PATH_PATTERNS`；
    4. 完整 L2/L3 证据有效，目标分支未漂移。
  - **脏工作区与对账**：若合并进入 `ref_landed` 但主工作区变脏，严格沿用现有 `needs_human_sync` 与 `reconcile_crash_state` 对账流程，绝不强制重置用户工作区。
- **有限自愈闭环**：L2 失败先做确定性归因（代码测试失败 vs 环境/防火墙/依赖/限流），仅代码失败且在预算与轮次上限（≤ 2 轮）内自动修复；L3 拒绝后返工必须生成新候选版本并使旧 L2/L3 证据失效后重跑。

### 7.4 Phase 4F：动态任务图与持续项目开发（P2，远期）

- 仅在 4A–4E 经评测验证后启动；采用“项目待办队列 + 检查点派生新 Mission / 只追加版本化子图”模型，严禁原地修改运行中拓扑；历史经验强制绑定 `repo_head_sha` 与失效路径条件。

---

## 8. 额度成本控制与评测策略

1. **开发期默认 0 真实模型**：`tests/run_parallel.py` 所有默认与 `--all` 命令均强制注入 `NICE_ALLOW_LIVE_MODELS=0` 并在适配器启动无 `custom_argv` 时硬拦截。
2. **T2 实测严格闸门**：`tests/live_smoke.py` 独立于 `test_*.py`，仅在变更协议适配层或发版前手动执行，强制指定 `--max-turns` 与 `--max-seconds`。
3. **T3 基准对照后置**：待 4A 任务集 + 4B 遥测 + 4C 上下文优化就位后，再对 A（单 Codex）/ B（单 Antigravity）/ C（固定四阶段）/ D（自主工作流）在相同固定 SHA 与预算下开展小样本起步对照，报告样本量、不确定性与独立隐藏测试缺陷率，**不预设节省百分比承诺**。

---

## 9. 安全不变量、故障恢复与迁移/回滚策略

### 9.1 不可退化的安全不变量

1. 仓库源码、工具输出、Skills 摘要、回放夹具与 4D 模型生成的 DAG 均为不可信数据，绝不可转化为权限或绕过策略校验。
2. 预算耗尽、限流或自动模式均不得跳过 L1 隔离 worktree、L2 OS 沙箱门禁、L3 固定 SHA 审阅回执与 L4 双 SHA CAS 合并。
3. 模型不可修改 `ProjectPolicy`、`DEFAULT_PROTECTED_PATH_PATTERNS`、或通过 `declared_protected_paths` 自我豁免受保护路径人工审批。
4. 所有事件、遥测原样扩展字段与录制数据必经 `StreamScrubber` / `scrub_secret_text`。

### 9.2 SQLite Schema v10 → v11 迁移与回滚的诚实边界

- **正确迁移入口与真实停写边界**：位于 `NiceStore._ensure_schema_columns`（`nice/core/store.py` L555）。注意既有 `.open.lock` 仅互斥新连接打开，**不阻塞已打开的旧连接继续向 v10 写入**。因此检测到 `user_version < 11` 需要升级时，必须在持有 `.open.lock` 后执行真正的数据库级停写边界：
  1. 先以短超时尝试获取 SQLite 数据库级独占锁（`PRAGMA locking_mode = EXCLUSIVE` + `BEGIN EXCLUSIVE`）；若存在其他活跃连接导致无法独占，**立即 fail-closed 中止升级**并提示用户关闭其他正在运行的 Nice 进程（绝不在存在并发旧写入连接时偷偷备份或迁移）；
  2. 在独占锁保护下先提交释放旧事务并执行 `PRAGMA wal_checkpoint(TRUNCATE)`，随后使用标准库 `sqlite3.Connection.backup()` 生成一致性快照 `<nice.db>.v10.bak`（确保包含全部已提交 WAL 帧，绝不使用裸文件拷贝），紧接着在**同一个保持独占的数据库连接与事务内**执行新增 3 张表的 `CREATE TABLE IF NOT EXISTS` 与 `PRAGMA user_version = 11` 提交，最后恢复 `locking_mode = NORMAL`。
- **回滚的诚实语义**：由于 `v0.4.0` 的 `probe_sqlite_schema_version_zero_mutation`（`store.py` L172）对 `user_version > 10` 执行 fail-closed 拒绝，**恢复 `<nice.db>.v10.bak` 仅能将数据库回退到升级迁移时点**，不会保留升级后新增的 Mission 进度（若未来确需“保留升级后进度的降级”，须另行提供显式降级导出脚本，删除新增 3 张表并重置 `user_version = 10`）。
- **迁移验收必覆测试**：① 存在未 checkpoint 的已提交 WAL 帧时升级与备份完整性；② 存在并发活跃外部连接时 fail-closed 拒绝升级且不损坏 v10 库；③ 迁移事务中途异常回滚后原 v10 库保持可读完整。
- **特性开关**：4B.2 预算硬拦截、4C 会话复用、4D 自动路由、4E 预授权自动合并均配独立开关，支持不回退代码一键回落至 `v0.4.0` 确定性行为。

---

## 10. 未决问题、假设、风险与待用户决策事项

### 10.1 已完成授权实测核实的技术假设（2026-12-07）

1. **Codex `account/rateLimits/read` 零生成实机探测（已核实）**：ChatGPT Plus 账号返回 `ordinaryUsageAllowed=true`、36 字符 `accountId`、`rateLimitsByLimitId["codex"]`（`planType="plus"`、`primary` 为 300 分钟 / 5h 窗口、`secondary` 为 10080 分钟 / 7d 窗口，均含 `usedPercent` 与 Unix 秒级 `resetsAt`，`spendControlReached=false`、`rateLimitReachedType=null`）。
2. **Antigravity ACP `usage_update` 短回合采样（已核实）**：`usage_update` 通知仅含上下文占用 `{"used", "size"}`；完整单回合 token 统计位于 `session/prompt` 返回体 `result.usage`（`inputTokens`/`outputTokens`/`cachedReadTokens`/`cachedWriteTokens`/`thoughtTokens`/`totalTokens`）。订阅总额度确认无对应 RPC，维持 `UNKNOWN`。

### 10.2 需要用户决策的事项

1. **是否批准以精简收敛后的 Phase 4A.1（修 2 个现存缺陷 + `NICE_ALLOW_LIVE_MODELS=0` 拦截 + 真实适配器 T1 协议集成测试）作为首个落地 PR？**
2. **对 4D Fast Path 的立场确认**：建议仅省去 `plan` + `plan_review` 两轮，仍保留 L2 门禁 + 轻量 L3 终审（或停在候选阶段）；若仍希望人工确认直接免 L3 合并，需明确是否调整 `WorkflowCandidateMergeService` 的 L3 硬不变量。
3. **Codex 软余量阈值与终审停机策略**：建议将 `20%` 设为可配置软阈值（仅限制非终审 Codex 节点）；但当上游明确返回 `ordinaryUsageAllowed=false` 时，终审节点亦自动暂停等待刷新。是否认可？
4. **两项 4B 前置探测是否分别授权**：① Codex 零生成 `account/rateLimits/read` RPC 探测；② Antigravity 极短回合 `usage_update` 采样。
5. **Phase 4E 首版交付边界**：是否确认限定在**本地目标分支 CAS 合并闭环**，远程 `git push` 留作独立授权阶段？

---

## 11. Codex 独立审阅记录

### 第 1 轮审阅（`gpt-6.2-sol`, `reasoning_effort=high`, 只读沙箱）

- **结论**：`NEEDS_REVISION`（确认基线、两处现存源码缺陷及 Codex 0.173.0 协议事实属实；识别 1 项 P0 + 8 项 P1 阻塞缺陷及 2 项 P2 精简建议）。
- **已全部修订闭合的 P0/P1 阻塞缺陷**：
  1. **P0（4A 审批边界与 `forbidden_roots`）**：已修正为仅隔离精确 DB/侧车/配置路径（绝不含 `db_path.parent/worktrees`），将通用越界硬拒绝前置至所有自动放行之前，取消模型 `declared_protected_paths` 自动豁免受保护路径人工审批，并要求 T1 覆盖 Desktop 默认目录布局（§5.2）。
  2. **P1（4A 自定义模型不可变锁）**：已扩展至覆盖 `antigravity.py` `_is_session_drifted` 与 `codex.py` `_on_priority_notification` 的独立不可变 `expected_model` 锁与漂移测试（§5.2）。
  3. **P1（4A 录放与零模型执行边界）**：已收窄 4A.1 为合成严谨 Mock 服务端（校验双向 `id`/回合/审批），在适配器无 `custom_argv` 启动入口强制执行 `NICE_ALLOW_LIVE_MODELS=0` 拦截，T1 纳入 `run_candidate_review` 并将 L2 编排测试与真实 OS 沙箱验收分列（§5.1–5.2）。
  4. **P1（4B 预占恢复与终审扣账）**：已新增 `budget_reservations` 持久化表（`reserved → dispatched → settled/refunded` + `owner_generation` 防陈旧写入），恢复仅返还 `reserved`、对 `dispatched` 保守计费，扣账覆盖 `run_candidate_review`，终审预留绑定实际可用独立 Provider，明确 token 上限仅作用于下一回合准入（§6.3）。
  5. **P1（4B 限流退避与写节点保护）**：已区分 `willRetry=True` / 最终 `turn.error` / ACP `RpcError`，写节点副作用未知严禁重试而走现有对账，`resetsAt` 仅触发刷新并核对 `accountId`/`limitId`，等待退出并发槽，预算暂停不用通用 `continue` 动作，Codex 用量按 `(threadId, turnId)` 去重并区分 `last` vs `total`（§6.1、§6.3）。
  6. **P1（4B SQLite 迁移回滚边界）**：已更正入口为 `_ensure_schema_columns`，改用 `sqlite3.Connection.backup()` 覆盖未 checkpoint WAL，诚实说明恢复 `.v10.bak` 回退至迁移时点并补充未 checkpoint WAL/中断验收（§9.2）。
  7. **P1（4C 会话复用边界）**：已收窄首版仅复用干净完成的同节点只读会话，绑定仓库/快照/代次/SHA 强键，校验返回会话 ID 并隔离 ACP `session/load` 历史回放（§7.1）。
  8. **P1（4D 生成图启用前策略校验）**：已新增冻结前 `validate_generated_workflow_policy`，校验写入意图、模型白名单、必需审阅、候选汇合与可用终审 Provider，并统一规划+修复总调用硬上限 ≤ 2 次（§7.2）。
  9. **P1（4E 项目策略消费点绑定）**：已要求自动工具审批发出前与自动合并 `before_executing_git_hook` 内均原子复核策略版本/有效期/撤销态/代次，传齐全部 9 项 `expected_*` 并核验固定 SHA 实际变更路径，脏工作区走现有同步对账（§7.3）。
- **已采纳的 P2 精简与修正**：更正 `nice/` 物理行数为 21,083 行；将“前后端 1:1”改为“核心图约束一致”；4A 优先复用 `*_custom_argv` 与最小 T1 集合、将通用录制与完整 7 仓库后置至 4A.2；4B 拆为 4B.1 纯观测 → 4B.2 预占拦截；4D 拆为 4D.1 确定性模板 → 4D.2 按需生成。

### 第 2 轮复审（`gpt-6.2-sol`, `reasoning_effort=medium`, 只读沙箱）与最终收敛

- **复审核验结果**：第 1 轮 9 项阻塞缺陷中 **6 项确认 `[已闭合]`**（#1 审批边界、#2 自定义模型锁、#5 限流与用量、#6 迁移入口与回退语义、#7 只读会话复用、#8 生成图冻结前门控），识别出 **3 项待收口细节 + 1 项新 P1 阻塞项** 及 2 条非阻塞提示。
- **第 2 轮后原地修订闭合项（遵守有限审阅轮次原则，不再额外消耗第 3 轮模型审阅，留待对应阶段 PR 实现时由测试与代码审阅实证）**：
  1. **#3 收口（唯一启动拦截方案）**：删除公共 resolver 拦截备选，统一为仅在 `CodexAdapter.start()` / `AntigravityAdapter.start()` 校验 `NICE_ALLOW_LIVE_MODELS=0` 下最终 `argv` 必为受控测试 Mock（拒绝真实 `agy`/`codex` 二进制，同时绝不误伤 L2 真实 `codex sandbox`）（§5.2）。
  2. **#4 收口（`budget_reservations` 复合唯一键禁 `NULL`）**：引入 `NOT NULL` 确定性 `scope_key`（`dag:<node_id>` / `rev:<candidate_id>`）组成 `UNIQUE(mission_id, owner_generation, scope_key, attempt_no)`，根治 SQLite `NULL != NULL` 穿透防重（§6.3）。
  3. **#9 收口（4E 策略复核与 `executing_git` 同事务）**：将策略版本/有效期/撤销态复核并入 `NiceStore.transition_workflow_merge_authorization` 的同一 `BEGIN IMMEDIATE` 事务，堵死 hook 返回后的微秒级撤销窗口（§7.3）。
  4. **新 P1 收口（迁移真实停写锁）**：明确 `.open.lock` 不拦已有连接；升级时先获取数据库级 `locking_mode = EXCLUSIVE` + `BEGIN EXCLUSIVE`（遇活跃并发连接即 fail-closed 中止），在独占连接内完成 checkpoint、一致性备份与 `user_version = 11` 提交（§9.2）。
  5. **非阻塞提示采纳**：`forbidden_roots` 复用 `NiceStore` 实际哈希锁路径（§5.2）；4C 明确修正 ACP 恢复响应缺省 `sessionId` 时的严格核对并补单测（§7.1）。
- **无未解决实质性分歧**：双方对 4A 优先、保留 L2+L3 安全不变量、4B 先观测后拦截、4E 首版限本地 CAS 合并、4F 与远程推送后置均达成完全一致；剩余 5 项产品策略取舍已列于 §10.2 交由用户决策。
