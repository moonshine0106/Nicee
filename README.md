# Nice Studio 0.7.1

**本地多智能体协作桌面工作台**。让不同的 AI 分工规划、写代码和审阅，在合并前逐项核对需求。

`Windows x64` · `Electron + React` · `Python 3.13 标准库` · `本机 CLI`

[从源码运行 0.7.1](#从源码开发与打包) · [第一次使用](docs/studio-guide.md) · [逐项验收](docs/acceptance-0.6.md) · [续改、版本对比与累计账单](docs/iteration-0.7.md)

**0.7.1 可以接着未合并的方案改。** 比如你喜欢方案 B 的雪山公路，想把白天改成夜晚，保留调速和暂停功能。选中 B，写下修改要求，核对要保留的功能，就能在新任务里继续。改完后可以并排看两版截图、需求和文件变化。

![在版本时间线中对比白天和夜晚的骑行页面，下方列出了需求和文件变化](docs/assets/version-comparison-0.7.1.png)

> **版本选择**　`main` 分支的源码版本为 **0.7.1**。目前的 [Windows x64 便携包](https://github.com/moonshine0106/Nicee/releases/download/v0.6.0/Nice-0.6.0-Windows-x64.zip) 和[校验文件](https://github.com/moonshine0106/Nicee/releases/tag/v0.6.0) 对应 **0.6.0**。要使用续改、版本对比和累计账单，请从源码启动。

> **说明**：此项目仅为本人做着自用，功能上已被成熟产品吊打。

---

## 为什么做 Nice？

我想让不同的 AI 分工写代码，也想在改动进入主分支前，看清它改了什么、跑过哪些测试、谁做了审阅。Nice Studio 把这些步骤放进同一个桌面工作台。它调用本机的 Codex、Antigravity、DeepSeek Harness、OpenCode 和 [Claude Code（离线测试版）](docs/claude-code.md)，沿用各自的登录和配置。

![Nice Studio 首页，左侧是项目任务，右侧可输入目标、添加附件和安排四阶段协作](docs/assets/studio-overview.png)

*截图为开发过程中的模拟项目。图中的「CLI 状态」现已整合到「模型与供应商」。*

- **安排分工**。写下目标，附上截图或文本，给规划、方案审阅、实现和终审分别选模型。也可以在画布上并行收集两份意见，再汇总给执行模型。
- **跟进任务**。代码在独立 Git 工作树里修改。运行时可以看模型发言、追加要求，或用 `Ctrl + K` 找回最近的任务。
- **核对需求**。逐条查看证据和验证方式。静态网页支持实测动画调速、播放或暂停、主题切换和刷新后的配色。不能确认的交互会标为「待验证」。
- **接着改**。从「版本时间线」选起点，预览哪些要求要保留、允许调整或废弃。启动前可查看推荐流程、预计调用次数和合并方式。
- **核对用量**。「任务账单」分别列出本轮、沿当前版本追溯的历次任务和整个项目的用量。查看历史证据与账单不会调用模型。
- **决定交付方式**。可以让满足条件的改动自动合并，也可以先保留候选。想比较两种实现时，使用双方案竞选，检查两边的测试、审阅和网页预览后再选一个合并。

[图解一次完整任务](docs/studio-guide.md) · [从源码启动](#从源码开发与打包)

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

## 快速开始

### 环境要求
- **运行 0.7.1 源码**需要 Git、Python 3.13 和 Node.js 24。请按[源码启动步骤](#从源码开发与打包)安装依赖。
- **运行 0.6.0 便携版**可直接解压启动。包内含桌面端和嵌入版 Python 3.13.17。
- **运行真实 AI 任务**需要 Git 和至少一个已配置的本机 CLI。绑定项目后，在「模型与供应商」检查模型列表。Claude Code 目前仅通过模拟测试，真实登录、第三方 API 和模型调用尚未验证。

### 模型与供应商

打开工作流编辑器或展开「高级选项」时，Nice 会并行读取五个 Agent 的模型列表。还没选项目时使用临时目录读取全局配置，绑定项目后会在项目目录重新扫描。打开「模型与供应商」、点选工作流节点的供应商或切回 Nice 也会触发检查。扫描成功后的 30 秒内复用结果，点「重新扫描」可以立即刷新。

供应商旁边的数字是本次检测到的可用模型数量。可以按名称、模型 ID 或推理档位搜索，也可以复制完整 ID。后台更新保留当前草稿和预设，已选模型消失时仍可查看原来的选择。模型列表来自各 CLI 的元数据，扫描不会发送推理请求，也不保证当前额度充足。

首页使用四阶段流程时，点「配置模型」或任一阶段，可以调整供应商、模型和推理档位。也可以从供应商的模型列表中点「分配」选择阶段。点「应用到草稿」后修改才生效，已保存的预设保持不变。自定义流程请在「编辑画布」中逐个配置节点。

使用 DeepSeek Harness 的用户可以在本机 ACP 配置中启用 OpenKodo 1214。0.7.1 在 DSH 报告该模型为当前可用模型时优先选用它，也支持手动选用可用的官方模型。[查看识别条件和切换步骤](docs/studio-guide.md#在-deepseek-harness-中选择模型)

### 使用步骤
1. **启动 Nice Studio**。使用 0.7.1 时[从源码运行](#从源码开发与打包)。使用 [0.6.0 便携包](https://github.com/moonshine0106/Nicee/releases/tag/v0.6.0) 时，完整解压到新目录后双击 `Nice.exe`。校验压缩包可运行 `Get-FileHash .\Nice-0.6.0-Windows-x64.zip -Algorithm SHA256`，与同名 `.sha256` 文件核对。
2. **确认模型可用**。在「模型与供应商」查看扫描结果。需要切换分工时，点「配置模型」，选好各阶段后点「应用到草稿」。
3. **选择工作区**。点「新建项目」选择空文件夹，Nice 会初始化本地 `main` 分支并创建初始提交。已有 Git 项目可点「绑定仓库」，之后可用「切换仓库」更换项目。
4. **输入目标，启动任务**。测试命令可以全部留空。模型还在扫描时，点「扫描后启动」或按 Ctrl + Enter，扫描成功后会自动启动一次。取消等待、修改目标或更改测试命令都会取消这次排队，草稿保留。
5. **查看结果**。在「需求验收清单」展开各项，进「候选与合并」看代码差异。默认自动路线和按需生成的流程通常会在满足条件后自动合并。想亲自确认，请在启动前核对交付方式。双方案需要你选定一个版本并确认合并。

### 怎样接着方案 B 改？

在 0.7.1 中打开原任务，在「继续修改」的「起点」选择方案 B。输入下一步要求后，先看「本轮新增和修改」，再展开「历史需求」。若旧功能仍然重要，把它设为「必须保留」。确认预计用量和合并方式后点「开始续改」。

想从已合并的代码开始时，在已完成任务里选择目标分支的「最新提交」，点「继续许愿」。这条路径不含尚未合并的方案。详见[起点选择、返工条件和各流程的预计调用次数](docs/iteration-0.7.md)。

### 怎样看懂验收结果？

清单会显示版本号和提交编号。先核对当前版本，再展开某项查看「证据」和「验证方式」。网页有实测记录时，展开「网页交互实测」还能看到操作前后的变化。双方案各有一份记录，切换版本和查看证据不会调用模型。

| 看到的情况 | 下一步 |
| --- | --- |
| 通过 | 看证据来自模型审阅还是浏览器实测。比如切换配色成功后，仍要单独核对阅读位置。 |
| 待验证 | 先查缺少哪条证据。终审因证据不足而暂停时，可点「重新审阅并补证」，沿用当前代码和有效测试。 |
| 未通过 | 先看失败原因。允许返工时，可点「针对这项再修一次」，让执行模型带着这条反馈修改并重新验证。 |

0.7.1 开启自动返工且预算充足时，缺少证据的终审会先在原提交上只读补查一次。发现有复现依据的缺陷后，再交给实现模型定向修复。补证和返工都会调用模型。网页实测面向可以直接打开的静态页面，依赖后端或构建步骤的项目请另配测试。参见[验收示例与支持范围](docs/acceptance-0.6.md)。

### 测试命令可以一直留空吗？

可以。新建任务显示「自动测试」时，Nice 会在代码写好后查找测试。只留空白行也会使用自动测试。找不到测试时，Nice 会让执行模型补写一次。代码测试失败时，轻量验收最多自动修复一轮，标准和严格最多两轮。实际次数还受返工总量限制。中断后恢复会保留已经用过的补测和修复次数。

- 点「手动添加命令」并填入命令后，本次只运行你指定的测试。点「恢复自动测试」会清空手动命令。切换仓库后，新任务也会回到自动测试。
- 便携版自带的是 Nice 的运行环境。项目用到的 Node.js、pytest 或其他依赖仍需在对应环境中可用。[自动识别范围和重跑条件](docs/l2-gate-route1-handoff.md)。
- 测试通过只说明已运行的检查通过了。例如，动画计算的单元测试通过，仍可能有浏览器加载或画面显示问题。

### 任务运行时看哪里？

「协作动态」和「模型发言」都支持 Markdown。已有任务重新打开后也能看到排好版的标题、列表、粗体和代码。发言里的链接显示标签，图片显示说明。

「候选与合并」优先显示当前版本的测试和审阅结果。多个版本可用下拉框切换。需要核对实现时展开「代码变更」，需要调整命令或换模型时展开「测试命令」或「手动审阅与变基」。

| 看到的情况 | 怎么处理 |
| --- | --- |
| 模型列表为空或显示「扫描中」 | 在「模型与供应商」点「重新扫描」，等待检测完成。若仍提示「需登录」或「未检测到」，检查对应 CLI 的配置。项目专属模型需要先绑定仓库。 |
| 测试环境未就绪 | 补齐环境后点「重跑门禁」。默认自动交付任务在原窗口核验通过后会继续。自定义工作流或显式暂停点按界面提示确认。 |
| 候选审阅超时 | 等待时间随推理档位和改动量调整。Nice 会自动重试一次，只重跑审阅。连续两次超时后，工作流暂停并保留代码和测试结果。点「继续审阅」，或在「候选与合并」换模型后点「执行审阅」。 |
| 手动复审已通过 | 在对应版本点「确认合并」。如果超时的终审是唯一未完成节点，合并成功会同时更新节点和任务状态。 |

---

## 从源码开发与打包

建议使用 **Windows x64**、**Node.js 24**、**Python 3.13** 与 **Git**。首次下载时在 PowerShell 运行以下命令。已有源码的用户可以从仓库根目录直接进入 `desktop`。

```powershell
git clone https://github.com/moonshine0106/Nicee.git
Set-Location Nicee
Set-Location desktop
npm ci
npm run start
```

只想使用工作台，启动后即可绑定项目。想自建便携包，可在 `desktop` 目录运行 `npm run package:win`。脚本会重新编译 Electron 主进程与 Vite 前端，下载嵌入式 Python 3.13.17 并核对 SHA-256，保留中英文语言包，将第三方许可证收集到 `resources/licenses/`。当前源码在本地生成 `dist/Nice-0.7.1-Windows-x64.zip`。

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
node dist-electron/tests/electron-smoke.js ..\dist\Nice-0.7.1-Windows-x64\Nice.exe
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
│       ├── acceptance.py              # 逐项验收结果与证据来源
│       ├── candidate_acceptance.py    # 将需求绑定到实现轮次，检查终审依据
│       ├── iteration.py               # 续改预览、起点和历史需求
│       ├── version_compare.py         # 按候选提交对比版本文件
│       ├── web_preview.py             # 从候选提交读取静态网页，收集实测结果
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

- [工作台图解](docs/studio-guide.md) · [模型配置与扫描](#模型与供应商) · [Claude Code 接入说明](docs/claude-code.md)
- [续改和流程选择](docs/iteration-0.7.md) · [版本对比](docs/iteration-0.7.md#对比两个版本) · [累计账单](docs/iteration-0.7.md#查看累计账单)
- **开发与验收入口**：[AGENTS.md](AGENTS.md) — 源码导航与离线测试入口；数据库结构以 [nice/core/store.py](nice/core/store.py) 为准。
- **关键专题文档**：
  - [docs/l2-gate-route1-handoff.md](docs/l2-gate-route1-handoff.md) — L2 双档门禁（本地默认 / 严格断网按需）说明
  - [docs/phase4e-authorization-cutoff.md](docs/phase4e-authorization-cutoff.md) — 项目预授权策略撤销与授权截止点说明
  - [docs/architecture-v0.4.md](docs/architecture-v0.4.md) — 工作流、审阅重试、合并与桌面显示的实现说明
  - [docs/workflow-studio-acceptance.md](docs/workflow-studio-acceptance.md) — Windows 桌面操作与验收清单
- **版本演进**：
  - `0.7.1` 识别替换和删除要求，区分补证与定向修复。可对比两版截图、需求和文件，按当前任务、续改历史和整个项目查看用量。支持 DSH 已配置的 OpenKodo 1214。
  - `0.7.0` 支持基于指定候选继续修改，重新验收历史需求，按改动推荐流程，并在版本时间线上回看来源。
  - `v0.6.0` 新增[需求验收清单、网页交互实测与版本证据](docs/acceptance-0.6.md)。证据不足时可重新审阅，明确失败时可指定一项返工。
  - `v0.5.0` 支持按阶段配置模型、添加附件、排队执行任务和对比两套实现。新版工作台可搜索任务历史、在画布中撤销和重做，并在交付概览检查网页预览与验收结果。
  - `v0.4.0`：收敛为纯桌面 **Nice Studio**，补充按需 DAG 规划、任务账单与配额观测、项目级预授权策略、极简模型发言流，以及双档 L2 质量门禁（默认本地工作树门禁，严格断网按需启用）。
  - `v0.3.0`：统一编排至 `WorkflowDagScheduler`，新增方案自动返工闭环与人工暂停检查点。
  - `v0.2.0`：首批 Windows x64 便携桌面端发布与隔离写分支治理。
- **历史设计归档**（仅供追溯早期演进）：[Phase 1](docs/phase1-implementation.md) · [Phase 2](docs/phase2-implementation.md) · [Phase 2 M2](docs/phase2-milestone2-implementation.md)
