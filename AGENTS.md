# Nice Studio 开发与验证

主线使用 Go、MyGo、React。旧版 Electron 的构建和测试说明保留在 Git 历史中。验证升级时，使用独立的数据目录和旧库副本。

## 按功能查找代码

| 功能 | 起点 |
| --- | --- |
| 用户操作和窗口通信 | `desktop/src`、`ui`、`main_windows.go`、`worker` |
| 任务编排、迭代和恢复 | `internal/engine`、`internal/orchestration`、`internal/recovery` |
| 项目权限、审批和合并 | `internal/approval`、`internal/consent`、`internal/engine/merge_windows.go` |
| 模型协议、进程生命周期 | `internal/providers`、`cmd/nice-supervisor`、`internal/winjob` |
| 数据库和任务状态 | `internal/storedb`、`internal/records`、`internal/taskstate` |
| 网页验收和预览 | `webcheck`、`internal/engine/web_windows.go`、`preview_windows.go` |

## 验证

- 日常回归设置 `$env:NICE_ALLOW_LIVE_MODELS = "0"`，在 Windows x64 上运行受影响包的 Go 测试。工作流和桥接可运行 `go test ./internal/engine ./worker`。
- 完整构建使用 `go run ./cmd/nice-build -verify`。构建工具会准备嵌入界面所需的文件，再执行测试和静态检查。已有输出时用 `-out` 指向新目录。
- 用户明确需要真实模型验收时，使用无远端的独立样本和单独的数据目录。标有 `niceliveprobe` 的程序只用于验收，不能用于分发。
- 提交前检查差异和文件清单。排除本机凭据、数据库、用户工作树、测试项目、依赖目录和便携包。
