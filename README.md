# Nice Studio 0.9.6

写下想做的功能，让 AI 在独立的 Git 工作树里规划、实现和审阅。你可以先看运行效果和代码差异，再决定继续改哪一版、什么时候合并。

**[下载 Windows x64 便携包 · 11.4 MiB](https://github.com/moonshine0106/Nicee/releases/download/v0.9.6/Nice-0.9.6-MyGo-Windows-x64.zip)**　[校验文件](https://github.com/moonshine0106/Nicee/releases/download/v0.9.6/Nice-0.9.6-MyGo-Windows-x64.zip.sha256)　[版本说明](https://github.com/moonshine0106/Nicee/releases/tag/v0.9.6)

[第一次使用](docs/studio-guide.md) · [模型配置与升级](docs/使用说明.md) · [验收记录](docs/verification-0.9.6.md) · [从源码构建](#从源码构建)

![Nice Studio 0.9.6 首次启动界面，左侧可新建项目或绑定仓库，中间填写目标和选择验收方式](docs/assets/studio-0.9.6.png)

## 开始使用

1. 准备 **Windows x64、Git for Windows 和 WebView2 Runtime**。网页验收还需要 Chrome 或 Edge。完整解压 ZIP，保留 `backend` 和 `licenses`，双击 `Nice.exe`。
2. 点击「新建项目」选择空目录，或用「绑定仓库」打开可信的 Git 项目。打开「模型与供应商」核对可用模型。
3. 输入目标，选择「网页验收」「自动检测」或「自定义测试」，确认计划后启动协作任务。第一次可以尝试[带操作步骤的复习计数器](docs/studio-guide.md#第一次任务)。
4. 检查候选版本的差异、验收结果和审阅意见。还想调整就从该版本继续修改。满意后确认合并到本地分支。

**模型需要自己配置。** 默认通过本机 DeepSeek Harness 的 ACP 接口使用 OpenKodo 1214。没有这个渠道时，可以[启用本机其他 CLI](docs/使用说明.md#选择模型和项目)。便携包不含账号或额度。任务会把必要的需求、附件和项目上下文交给所选服务。

## 主分支更新

`main` 已包含发布后的一轮改进。快速切换任务时，迟到的旧请求不会覆盖新选择。任务运行期间可以继续查看新增的模型发言。打开含多个候选版本的任务时，程序会批量读取验收证据，并从同一个数据库快照生成任务详情。

上方的 **v0.9.6 便携包**仍对应发布时的代码。要使用这些更新，请[从主分支构建](#从源码构建)，并使用同一次构建生成的完整程序和 `backend` 目录。

## 0.9.6 发布版的变化

- **桌面程序换成 Go、MyGo 和 React。** 界面使用 WebView2，任务执行、审批和数据库读写由 Go 负责。运行 Nice 无需另装 Electron、Python 或 Go。所选 CLI 和项目测试工具仍需各自的运行环境。
- **在浏览器里验收。** 为静态网页写下点击、输入、刷新和检查步骤，在结果里核对操作前后截图。测试没有通过时，可根据出错步骤继续修改。
- **从上一个版本接着做。** 未合并的候选也可以作为下一轮的起点。通过版本时间线比较文件和需求变化，分别查看本轮、历次续改和项目累计用量。
- **中断后回到原任务。** 重新打开同一项目，检查上次的规划、工作树和候选状态，再选择继续、补交或重试。过期的确认不能用于新的任务状态。

## 从旧版升级

请先退出旧版，把 0.9.6 解压到新文件夹。**不要覆盖原目录。** 从 Electron 版升级后，重新绑定原仓库，可在「项目权限」中查看原版任务摘要。未完成的任务和旧授权不会自动带入。使用过 MyGo 版的用户请先[备份数据并核对测试命令](docs/使用说明.md#安装与升级)。

## 从源码构建

在 Windows x64 上准备 Git、Go 1.27.3、Node.js 22.12 以上兼容版本和 npm。在 PowerShell 中运行以下命令构建最新源码。若要构建发布版，请把第一行的 `--branch main` 改成 `--branch v0.9.6`。

```powershell
git clone --branch main --depth 1 https://github.com/moonshine0106/Nicee.git
Set-Location Nicee
go run ./cmd/nice-build -verify
```

首次构建会下载锁定的依赖。构建工具执行 TypeScript 检查、Vite 构建、Go 测试、打包后端启动检查和 `go vet`，验证阶段关闭模型调用。完成后从 `dist/Nice-0.9.6-MyGo-Windows-x64/Nice.exe` 启动。ZIP 和校验文件也在 `dist` 下。再次构建可用 `-out` 指定新目录。

主分支的验证构建还会检查前后端版本并运行前端测试。安装依赖后，也可在 `desktop` 目录执行 `npm test`。浏览器测试通过模拟桌面接口检查页面交互。设定 `$env:NICE_TEST_HEADLESS_BROWSER = "1"` 可以要求 Chrome 或 Edge 必须参与验证。工作流状态的写入规则见[节点状态转换](internal/engine/节点状态转换.md)。

> 此项目仅为本人做着自用，功能上已被成熟产品吊打。
