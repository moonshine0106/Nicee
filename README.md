# Nice Studio

**本地多智能体协作桌面工作台** — 让不同的 AI 在同一条工作流里分工协作、互审代码、跑通测试再合并。

`Windows x64 便携版` · `Electron + React` · `纯 Python 3.13 标准库（零第三方依赖）` · `本机 CLI`

> **说明**：此项目仅为本人做着自用，功能上已被成熟产品吊打。

---

## 为什么做 Nice？

单跑一个 AI 写代码容易有盲区，直接放它改主分支又容易把工作区弄乱。**Nice Studio** 可以让 Codex、Antigravity、DeepSeek Harness、OpenCode 和 [Claude Code（离线测试版）](docs/claude-code.md) 在同一个项目里合作。各 CLI 沿用自己的登录和配置。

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
  - 支持受保护路径人工二次授权、独立跨提供方代码终审（L3）、更新基线（Rebase）与双 SHA CAS 原子合并（L4）。
  - 提供连续工具授权弹窗、精简模型发言流、多提供方配额观测与任务用量账单，以及可选的项目级预授权策略（Phase 4E）。

---

## 快速开始（Windows x64 便携版）

### 环境要求
- **运行应用本身**：便携包已内置桌面端与官方嵌入版 **Python 3.13.17**，**无需单独安装 Python 或 Node.js**。
- **运行真实 AI 任务**需要 Git 和至少一个已配置的本机 CLI。绑定项目后，在「CLI 状态」检查模型列表。Claude Code 目前仅通过模拟测试，真实登录、第三方 API 和模型调用尚未验证。

### 自动获取模型

打开工作流编辑器或展开「高级选项」时，Nice 会并行读取五个 Agent 的模型列表。还没选项目时使用临时目录读取全局配置，绑定项目后会在项目目录重新扫描。点击提供方选择框、打开「CLI 状态」或切回 Nice 也会触发检查。扫描成功后的 30 秒内复用结果，可在「CLI 状态」手动立即刷新。

提供方旁边的数字是本次检测到的可用模型数量。后台更新保留当前草稿和预设，已选模型消失时仍可查看原来的选择。模型列表来自各 CLI 的元数据，扫描不会发送推理请求，也不保证当前额度充足。

### 使用步骤
1. 从 [GitHub Releases](https://github.com/moonshine0106/Nicee/releases) 下载便携 ZIP，或按下方步骤从最新源码自行打包。
2. **完整解压整个压缩包**（保留完整目录结构，不要单独拖出 `Nice.exe`），双击 `Nice.exe` 启动 **Nice Studio**。
3. **选择工作区**。点「新建项目」选择空文件夹，Nice 会初始化本地 `main` 分支并创建初始提交。已有 Git 项目可点「绑定仓库」，之后可用「切换仓库」更换项目。
4. **输入目标，启动任务**。测试命令可以全部留空。模型还在扫描时，点「扫描后启动」或按 Ctrl + Enter，扫描成功后会自动启动一次。取消等待、修改目标或更改测试命令都会取消这次排队，草稿保留。
5. **查看结果**。默认路线和按需生成的工作流在测试、独立审阅及合并条件都满足时自动合并。自定义工作流需要在「候选与合并」点「确认合并」。合并成功后，点任务右上角的「打开工作目录」即可进入项目根目录。

### 测试命令可以一直留空吗？

可以。新建任务显示「自动测试」时，Nice 会在代码写好后查找测试。只留空白行也会使用自动测试。找不到测试时，Nice 会让执行模型补写一次。测试失败后最多自动修复两轮。中断后恢复会保留已经用过的补测和修复次数。

- 点「手动添加命令」并填入命令后，本次只运行你指定的测试。点「恢复自动测试」会清空手动命令。切换仓库后，新任务也会回到自动测试。
- 便携版自带的是 Nice 的运行环境。项目用到的 Node.js、pytest 或其他依赖仍需在对应环境中可用。[自动识别范围和重跑条件](docs/l2-gate-route1-handoff.md)。
- 测试通过只说明已运行的检查通过了。例如，动画计算的单元测试通过，仍可能有浏览器加载或画面显示问题。

### 任务运行时看哪里？

「协作动态」和「模型发言」都支持 Markdown。已有任务重新打开后也能看到排好版的标题、列表、粗体和代码。发言里的链接显示标签，图片显示说明。

「候选与合并」优先显示当前版本的测试和审阅结果。多个版本可用下拉框切换。需要核对实现时展开「代码变更」，需要调整命令或换模型时展开「测试命令」或「手动审阅与变基」。

| 看到的情况 | 怎么处理 |
| --- | --- |
| 模型显示「绑定项目后检测」或「扫描中」 | 打开编辑器，等自动扫描完成。若仍提示「需登录」或「未检测到」，检查对应 CLI 的配置。项目专属模型需要先绑定仓库。 |
| 测试环境未就绪 | 补齐环境后点「重跑门禁」。默认自动交付任务在原窗口核验通过后会继续。自定义工作流或显式暂停点按界面提示确认。 |
| 候选审阅超时 | 等待时间随推理档位和改动量调整。Nice 会自动重试一次，只重跑审阅。连续两次超时后，工作流暂停并保留代码和测试结果。点「继续审阅」，或在「候选与合并」换模型后点「执行审阅」。 |
| 手动复审已通过 | 在对应版本点「确认合并」。如果超时的终审是唯一未完成节点，合并成功会同时更新节点和任务状态。 |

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
│            └── Adapters (ACP / Codex RPC / Claude stream-json)            │
└───────────────────────────────────────────────────────────────────────────┘
```

```text
Nice/
├── nice/                              # 纯 Python 3.13 标准库后端（dependencies = []）
│   ├── config.py                      # 模型画像、受保护路径模式与超时常量
│   ├── desktop_workflow_worker.py     # Electron NDJSON 工作进程与事件流驱动
│   ├── adapters/                      # 模型注册表与各 CLI 的协议适配器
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
  - [docs/architecture-v0.4.md](docs/architecture-v0.4.md) — 工作流、审阅重试、合并与桌面显示的实现说明
  - [docs/workflow-studio-acceptance.md](docs/workflow-studio-acceptance.md) — Windows 桌面操作与验收清单
- **版本演进**：
  - `v0.4.0+`：收敛为纯桌面 **Nice Studio**，补充按需 DAG 规划、任务账单与配额观测、项目级预授权策略、极简模型发言流，以及双档 L2 质量门禁（默认本地工作树门禁，严格断网按需启用）。
  - `v0.3.0`：统一编排至 `WorkflowDagScheduler`，新增方案自动返工闭环与人工暂停检查点。
  - `v0.2.0`：首批 Windows x64 便携桌面端发布与隔离写分支治理。
- **历史设计归档**（仅供追溯早期演进）：[Phase 1](docs/phase1-implementation.md) · [Phase 2](docs/phase2-implementation.md) · [Phase 2 M2](docs/phase2-milestone2-implementation.md)
