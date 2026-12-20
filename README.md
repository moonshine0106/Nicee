# Nice Studio 0.9.7

写下想做的功能，让 AI 在独立的 Git 工作树里规划、实现和审阅。你可以先看运行效果和代码差异，再决定继续改哪一版、什么时候合并。

**[下载 Windows x64 便携包 · 11.4 MiB](https://github.com/moonshine0106/Nicee/releases/download/v0.9.7/Nice-0.9.7-MyGo-Windows-x64.zip)**　[校验文件](https://github.com/moonshine0106/Nicee/releases/download/v0.9.7/Nice-0.9.7-MyGo-Windows-x64.zip.sha256)　[版本说明](https://github.com/moonshine0106/Nicee/releases/tag/v0.9.7)

[第一次使用](docs/studio-guide.md) · [模型配置与升级](docs/使用说明.md) · [验收记录](docs/verification-0.9.7.md) · [从源码构建](#从源码构建)

![Nice Studio 0.9.7 首次启动界面，左侧可新建项目或绑定仓库，中间填写目标和选择验收方式](docs/assets/studio-0.9.7.png)

## 开始使用

1. 准备 **Windows x64、Git for Windows 和 WebView2 Runtime**。网页验收还需要 Chrome 或 Edge。完整解压 ZIP，保留 `backend` 和 `licenses`，双击 `Nice.exe`。
2. 点击「新建项目」选择空目录，或用「绑定仓库」打开可信的 Git 项目。打开「模型与供应商」核对可用模型。
3. 输入目标，选择「网页验收」「自动检测」或「自定义测试」，确认计划后启动协作任务。第一次可以尝试[带操作步骤的复习计数器](docs/studio-guide.md#第一次任务)。
4. 检查候选版本的差异、验收结果和审阅意见。还想调整就从该版本继续修改。满意后确认合并到本地分支。

**模型需要自己配置。** 默认通过本机 DeepSeek Harness 的 ACP 接口使用 OpenKodo 1214。没有这个渠道时，可以[启用本机其他 CLI](docs/使用说明.md#选择模型和项目)。便携包不含账号或额度。任务会把必要的需求、附件和项目上下文交给所选服务。

## 0.9.7 有哪些改进

- **边运行边看模型发言。** 打开发言面板后，新内容会分批追加。切回窗口、连接恢复或任务结束时，程序会补读遗漏的片段。
- **切换任务时保留当前选择。** 旧任务的延迟响应不会把页面切回去。替换不可用的模型后，已经作废的匹配请求也会结束。
- **查看候选版本时少等一会儿。** 任务、节点、验收证据和账单从同一份数据库快照读取。多个历史候选的证据按批查询，合并前仍会单独复核。
- **避免误用过期的确认。** 审批对应的状态发生变化时，界面会重新核对最新任务。受保护路径的旧授权不能用于新的变更。

## 从旧版升级

完成正在写入的任务，退出旧版并[备份数据](docs/使用说明.md#安装与升级)。把 0.9.7 **完整解压到新文件夹**。新版调整了模型发言接口，请使用同一包里的 `Nice.exe` 和 `backend`，不要混用新旧文件。

0.9.6 用户可重新打开原项目，检查任务历史和候选版本。两个版本共用数据目录，请分开运行。从 Electron 版升级后，可以在「项目权限」里查看原版任务摘要，未完成的任务和旧授权不会自动带入。

## 从源码构建

在 Windows x64 上准备 Git、Go 1.27.3、Node.js 22.12 以上兼容版本及 npm。要构建本次发布的源码，请在 PowerShell 中运行以下命令。

```powershell
git clone --branch v0.9.7 --depth 1 https://github.com/moonshine0106/Nicee.git
Set-Location Nicee
go run ./cmd/nice-build -verify
```

首次构建会下载锁定的依赖。验证阶段会关闭模型调用，核对前后端版本，执行前端测试、TypeScript 检查、Vite 构建、Go 测试、打包后端启动检查和 `go vet`。完成后从 `dist/Nice-0.9.7-MyGo-Windows-x64/Nice.exe` 启动。ZIP 和校验文件也在 `dist` 下。再次构建可用 `-out` 指定新目录。

安装依赖后，可在 `desktop` 目录执行 `npm test`。浏览器测试通过模拟桌面接口检查页面交互。设定 `$env:NICE_TEST_HEADLESS_BROWSER = "1"` 可以要求 Chrome 或 Edge 必须参与验证。工作流状态的写入规则见[节点状态转换](internal/engine/节点状态转换.md)。

> 此项目仅为本人做着自用，功能上已被成熟产品吊打。
