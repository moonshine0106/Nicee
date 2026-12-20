# Nice Studio 0.9.7 验收记录

[Windows x64 发布页](https://github.com/moonshine0106/Nicee/releases/tag/v0.9.7) · [安装与校验](使用说明.md#安装与升级) · [源码构建](../README.md#从源码构建)

Windows x64 便携包 `Nice-0.9.7-MyGo-Windows-x64.zip` 共 11,913,642 字节，SHA-256 为 `2847ec3a689b90a0861c34cd192727db13e2df7020ea37f6d786a159d46286d5`。下载后请用发布页同名的 `.sha256` 文件核对。

## 实测结果

| 检查项 | 结果 |
| --- | --- |
| 正式版桌面 | 将发布 ZIP 解压到空目录，使用单独的数据目录启动。窗口标题和[首页](assets/studio-0.9.7.png)显示 MyGo 0.9.7，界面显示「系统就绪」。核对新建项目、绑定仓库、模型与供应商三个入口后关闭，退出码为 0 |
| [打包后端](../worker/runtime_windows_test.go) | 使用同一份临时数据，连续两次启动和关闭 Go 后端，核对协议版本 2、空闲队列和工作目录清理 |
| 前端与桌面通信 | 18 项测试全部通过，跳过 0 项。通过 TypeScript 检查、版本校验和 Vite 构建。Chrome 使用模拟桌面接口加载实际 React 组件和随包桥接脚本，覆盖切换任务、过期响应、分页追加和断线补读 |
| 后端 | 24 个有测试的 Go 包通过，另有 4 个包无独立测试文件。`go vet` 通过。覆盖节点状态转换、审批、受保护路径、候选合并、中断恢复和网页验收 |
| 文件清单 | 对比 ZIP 与构建目录中的 15 个文件，内容全部一致。包含主程序、两个后端及 12 份许可证，未包含测试启动器、调试脚本或用户数据 |

## 两项重点回归

- [模型发言](../internal/engine/speech_windows_test.go)按任务和代次读取。混入其他类型事件后，321 条发言按顺序分 11 页读完。另用[浏览器交互测试](../desktop/tests/studio.browser.tsx)验证任务尚在运行时可以显示第 201 条，重复通知不会重复追加。
- [任务详情](../internal/engine/view_snapshot_windows_test.go)使用两个数据库连接交错读写。在一次详情读取中途提交变更，第一次读取应保留变更前的完整状态，下一次读取应得到变更后的完整状态。另用 33 个候选验证跨批次的顺序和证据归属。

## 如何复核

在 Windows x64 上使用 Go 1.27.3、Node.js 24.19.0、npm 11.17.0 和 Chrome。本次按锁文件准备依赖，通过 `go mod verify`。在干净源码目录中运行以下命令，确保浏览器测试必须执行。

```powershell
$env:NICE_ALLOW_LIVE_MODELS = '0'
$env:NICE_TEST_HEADLESS_BROWSER = '1'
go run ./cmd/nice-build -verify
```

本次未使用真实模型账号，未在个人项目上测试升级。Vite 仍提示主脚本压缩后大于 500 kB。模型可用性取决于本机工具、账号和额度。历史版本的验证范围见 [0.9.6 验收记录](https://github.com/moonshine0106/Nicee/blob/v0.9.6/docs/verification-0.9.6.md)。
