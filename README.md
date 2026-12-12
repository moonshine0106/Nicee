# Nice Studio

**本地多智能体协作桌面工作台** — 让 **OpenAI Codex** 与 **Google Antigravity** 在同一条工作流里分工协作、互审代码、跑通测试再合并。

`Windows x64 便携版` · `Electron + React` · `纯 Python 3.13 标准库（零第三方依赖）` · `原生 CLI 长连接`

> **说明**：此项目仅为本人做着自用，功能上已被成熟产品吊打。

---

## 为什么做 Nice？

单跑一个 AI 写代码容易有盲区，直接放它改主分支又容易把工作区弄乱。**Nice Studio** 通过官方长连接协议接入你本机已登录的 **Codex CLI**（`codex app-server --stdio`）和 **Antigravity CLI**（`agy acp --sandbox`），完整保留双方原生能力与登录态，把多模型协作变成一条可控的本地流水线：

- **异构分工，自由混搭**：规划、方案评审、代码实现、代码终审按节点自由选择提供商、模型与推理档位，并可保存为预设复用。
- **一句话交付**。输入目标，Nice 会选路线并安排实现、测试和独立审阅。默认路线与按需生成的工作流在满足条件后自动合并到目标分支。填入自己的测试命令也能自动交付。
- **隔离开发**。修改在独立 Git 工作树里完成。未发现测试时可以补一次测试，代码测试失败后还可自动修复最多两轮。环境不支持时保留候选，方便原地重试。
- **查看结果**。运行视图提供模型发言、完整差异、测试结果和任务账单。同源审阅、受保护路径或目标分支变化等情况会保留候选，等待处理。

<!--
界面预览预留位（建议后续放入 1–2 张主界面 / DAG 编排截图到 docs/assets/ 后取消注释）：
![Nice Studio 主界面](docs/assets/studio-overview.png)
-->

---

## 核心功能

- **可视化 DAG 工作流与按需规划**
  - 内置标准四阶段模板：**方案规划 (`plan`) → 方案评审 (`review`, 支持自动打回返工) → 隔离实现 (`execute`, `modify_code`) → 代码终审 (`review`, `candidate_diff`)**。
  - 支持自定义串行 / 并行多节点 DAG（最多 32 节点、96 条边，含 `plan` / `execute` / `review` / `summarize` 四类节点）、方案自动返工（1–5 轮）、任意节点人工暂停检查点（`pause_after_complete`），以及按任务目标自动推荐路线与按需生成 DAG。
- **双档 L2 质量门禁**
  - **本地门禁（默认）**：在匹配候选提交的独立 Git worktree 中运行配置的测试命令，通过进程树管理及时回收子进程，并在测试前后校验 `HEAD` 与工作区洁净度。按当前用户权限运行，适合信任的本地项目，不要求开启宿主防火墙。
  - **严格断网门禁（按需 / 项目签署策略）**：在发起区按需勾选，或在启用项目级无人值守自动合并时强制启用。启动前预检环境、正式执行前复查，失败时明确区分「门禁环境未就绪」与「测试断言失败」，环境恢复后支持在原候选上就地重跑，不浪费前面已消耗的模型额度。
- **候选治理、审批与可观测性**
  - 支持受保护路径人工二次授权、独立跨提供方代码终审（L3）、显式 Rebase 与双 SHA CAS 原子合并（L4）。
  - 提供连续工具授权弹窗、精简模型发言流、多提供方配额观测与任务用量账单，以及可选的项目级预授权策略（Phase 4E）。

---

## 快速开始（Windows x64 便携版）

### 环境要求
- **运行应用本身**：便携包已内置桌面端与官方嵌入版 **Python 3.13.17**，**无需单独安装 Python 或 Node.js**。
- **运行真实 AI 任务**：本机已安装 **Git**，并已安装且登录 **Codex CLI**（`codex`）和 / 或 **Antigravity CLI**（`agy`）。

### 使用步骤
1. 从 [GitHub Releases](https://github.com/moonshine0106/Nicee/releases) 下载便携 ZIP，或按下方步骤从最新源码自行打包。
2. **完整解压整个压缩包**（保留完整目录结构，不要单独拖出 `Nice.exe`），双击 `Nice.exe` 启动 **Nice Studio**。
3. **绑定工作区**：
   - **新建项目**：选中或新建一个空文件夹，Nice 会自动初始化本地 `main` 分支与初始提交。
   - **绑定 Git 仓库**：直接选择已有本地 Git 项目。
4. **编排并启动任务**：
   - 输入任务目标，按需配置测试门禁命令（默认本地门禁，按需可勾选「严格断网门禁」）或打开 DAG 编辑器自定义节点与模型。
   - 如果模型还在扫描，可直接点「扫描后启动」或按 Ctrl + Enter。扫描成功后自动启动一次。点「取消等待」、修改目标或改变测试命令会取消这次等待，草稿保留。
   - 默认任务因测试环境问题暂停时，修好环境后点「重跑门禁」。在原窗口中，当前候选通过测试后会自动继续审阅，无需再点「继续流程」。自定义流程和手动暂停点仍由你确认。
   - 默认路线下，测试与完整独立审阅通过且合并条件满足时，Nice 会更新目标分支。自定义工作流保留手动合并，勾选的暂停检查点仍然生效。自动路线在最后一个检查点确认后继续交付，无需重复测试和终审。

---

## 从源码开发与打包

开发环境需要 **Windows x64**、**Node.js (v20+)**、**Python 3.13** 与 **Git**：

```powershell
# 1. 安装桌面端依赖并以开发模式启动
cd desktop
npm ci
npm run start

# 2. 干净重建并生成 Windows x64 便携 ZIP（输出至根目录 dist/）
npm run package:win
```

`npm run package:win` 会自动清空并重编 Electron 主进程与 Vite 前端、拉取并校验 SHA-256 固定的嵌入式 Python 3.13.17、裁剪语言包（仅保留 `zh-CN.pak` 与 `en-US.pak`）、收集第三方许可证至 `resources/licenses/`，并输出高压缩比便携包 `dist/Nice-0.4.0-Windows-x64.zip`。

---

## 运行测试

在仓库根目录执行（首次跑桌面端测试前需在 `desktop/` 下执行一次 `npm ci`）：

```powershell
# 日常快速回归（核心 Python 套件 + 桌面端 typecheck / 单测并行）
python tests/run_parallel.py --fast --desktop

# 全量 Python 多进程并发测试
python tests/run_parallel.py

# 全仓库终检（全量 Python + 桌面端 typecheck / 单测 / Electron 交互冒烟）
python tests/run_parallel.py --all
```

也可以在 `desktop/` 目录下使用等效快捷命令，或直接验证打包后的 `Nice.exe`：

```powershell
cd desktop
npm run test:fast
npm run test:all

# 对解压后的便携包运行独立冒烟
node dist-electron/tests/electron-smoke.js ..\dist\Nice-0.4.0-Windows-x64\Nice.exe
```

按模块过滤或调整并发数：

```powershell
python tests/run_parallel.py test_route1_gate_modes -v
python tests/run_parallel.py -w 12 --by-file -v
```

---

## 系统架构与仓库结构

```text
┌───────────────────────────────────────────────────────────────────────────┐
│ Electron Renderer (React 19 + Vite, nice-app://app, Strict CSP)          │
│  TopBar · StudioSidebar · StudioComposer · WorkflowEditor · RunView       │
└───────────────────────────────┬───────────────────────────────────────────┘
                                │ contextBridge (preload.ts, opaque handles)
┌───────────────────────────────▼───────────────────────────────────────────┐
│ Electron Main Shell (main.ts · security.ts · workflowClient.ts)           │
│  IPC Sender Guard · Native 2-Stage Confirmation · MissionPresetStore      │
└───────────────────────────────┬───────────────────────────────────────────┘
                                │ Stdio NDJSON (python -s -E, isolated env)
┌───────────────────────────────▼───────────────────────────────────────────┐
│ Process Supervisor (nice/runtime/job_launcher.py, Win32 Job Object)       │
│  └── nice/desktop_workflow_worker.py (Control Queue + Bounded Event Bus)  │
│       └── WorkflowDagScheduler (nice/core/workflow_scheduler.py)          │
│            ├── workflow_graph.py / workflow_planner.py / workflow_policy  │
│            ├── workflow_candidates.py / workflow_merge.py / quality_gate  │
│            ├── project_policy.py / budget.py / approval.py / workspace    │
│            ├── store.py (SQLite WAL) / scrubbing.py / discovery.py        │
│            └── Adapters: AntigravityAdapter (ACP) & CodexAdapter (RPC)    │
└───────────────────────────────────────────────────────────────────────────┘
```

```text
Nice/
├── nice/                              # 纯 Python 3.13 标准库后端（dependencies = []）
│   ├── config.py                      # 模型画像、受保护路径模式与超时常量
│   ├── desktop_workflow_worker.py     # Electron NDJSON 工作进程与事件流驱动
│   ├── adapters/                      # Codex (app-server) 与 Antigravity (ACP) 长连接适配器
│   ├── runtime/                       # 子进程封装与 Win32 Job Object 监督器 (job_launcher.py)
│   └── core/                          # 工作流引擎、门禁、策略、存储与隔离核心
│       ├── workflow_graph.py          # DAG 拓扑校验器（冻结前的后端权威校验）
│       ├── workflow_planner.py        # 路线推荐与按需 DAG 规划
│       ├── workflow_scheduler.py      # 统一 DAG 调度器（并发、返工、检查点、恢复）
│       ├── workflow_candidates.py     # 隔离 worktree 候选提交、L2 门禁归因与 L3 审查
│       ├── workflow_merge.py          # 双 ref / 双 SHA CAS 原子合并服务 (L4)
│       ├── workflow_policy.py         # 风控分级、受保护路径与固定 SHA diff 校验
│       ├── quality_gate.py            # 双档质量门禁执行器（本地工作树 / 严格断网沙箱）
│       ├── project_policy.py          # 项目级预授权策略与无人值守边界
│       ├── budget.py                  # 用量观测、配额冷却与任务账单
│       ├── approval.py                # 工具授权 Broker 与工作区边界守卫
│       ├── workspace.py               # FrozenGitContext、Git worktree 与跨进程锁
│       ├── store.py                   # SQLite WAL 持久化与迁移管理
│       ├── discovery.py               # 本机 CLI 与模型能力探测
│       ├── scrubbing.py               # 流式密钥与敏感信息脱敏
│       └── models.py                  # 核心领域数据模型
├── desktop/                           # Electron + React + TypeScript 桌面端
│   ├── electron/                      # 主进程、安全壳、Worker 客户端与 Preload
│   ├── src/                           # Studio UI 组件、DAG 编辑器、发言流与状态管理
│   ├── scripts/package-win.py         # Windows x64 便携版构建脚本
│   └── tests/                         # 桌面单测与 Electron 交互冒烟脚本
├── tests/                             # Python 单元、安全不变量与多进程并发测试入口
└── docs/                              # 设计规范、交接说明与历史阶段归档
```

<details>
<summary>安全边界与进程隔离细节（面向进阶开发者）</summary>

- **Electron 渲染隔离**：生产态仅加载 `nice-app://app/`，启用严格 CSP（`connect-src 'none'`、`object-src 'none'`、`frame-ancestors 'none'`）与 `validateIpcSender`；渲染层仅持有不透明句柄（`w_` / `m_` / `a_`），不直接暴露本机绝对路径。
- **受控子进程与清理**：通过 Win32 Job Object（`KILL_ON_JOB_CLOSE`）托管后端进程树，主进程异常退出时自动回收；正常关闭走 `control_shutdown` 协议。
- **Git 与数据防污染**：`FrozenGitContext` 冻结 Git 配置防御恶意 hook / `filter` / `alias`；流式脱敏器（`nice/core/scrubbing.py`）在事件流与 UI 投影前清除凭据；SQLite 打开前执行零修改 WAL Schema 版本探针。

</details>

---

## 文档导航与版本演进

- **开发与验收入口**：[AGENTS.md](AGENTS.md) — 源码导航与离线测试入口；数据库结构以 [nice/core/store.py](nice/core/store.py) 为准。
- **关键专题文档**：
  - [docs/l2-gate-route1-handoff.md](docs/l2-gate-route1-handoff.md) — L2 双档门禁（本地默认 / 严格断网按需）说明
  - [docs/phase4e-authorization-cutoff.md](docs/phase4e-authorization-cutoff.md) — 项目预授权策略撤销与授权截止点说明
  - [docs/architecture-v0.4.md](docs/architecture-v0.4.md) — v0.4.0 架构快照（历史设计参考）
- **版本演进**：
  - `v0.4.0+`：收敛为纯桌面 **Nice Studio**，补充按需 DAG 规划、任务账单与配额观测、项目级预授权策略、极简模型发言流，以及双档 L2 质量门禁（默认本地工作树门禁，严格断网按需启用）。
  - `v0.3.0`：统一编排至 `WorkflowDagScheduler`，新增方案自动返工闭环与人工暂停检查点。
  - `v0.2.0`：首批 Windows x64 便携桌面端发布与隔离写分支治理。
- **历史设计归档**（仅供追溯早期演进）：[Phase 1](docs/phase1-implementation.md) · [Phase 2](docs/phase2-implementation.md) · [Phase 2 M2](docs/phase2-milestone2-implementation.md)
