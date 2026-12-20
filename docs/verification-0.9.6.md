# Nice Studio 0.9.6 验收记录

[Windows x64 发布页](https://github.com/moonshine0106/Nicee/releases/tag/v0.9.6) · [安装和校验](使用说明.md#安装与升级) · [构建步骤](../README.md#从源码构建)

本次发布使用已验收的 Windows x64 便携包，压缩文件大小为 11,961,392 字节。请使用发布页的校验文件核对下载结果。自行构建时，工具版本和打包环境可能影响文件摘要。

| 项目 | 结果 |
| --- | --- |
| 便携包 | 共 15 个文件，包含主程序、两个 Go 后端和 12 份许可证。逐文件核对通过，未包含测试启动入口 |
| 正式版启动 | 从 ZIP 解压后，用空数据目录打开。首屏显示 MyGo 0.9.6，桌面接口可用，正常退出。后端两次启动均完成协议版本 2 的握手并正常退出 |
| 构建检查 | TypeScript、Vite、Go 测试及 `go vet` 通过。26 个 Go 包有通过的测试 |
| Git 和模型 | 两次独立测试各调用 OpenKodo 1214 三次，分别用于规划、修改及审阅。规划后关闭并重开，过期确认被拒绝。完成后检查合并内容、两个父提交和工作树同步，重复合并被拒绝 |
| 多轮迭代 | 离线模拟写入中断并恢复，随后从上一候选连续修改六轮，逐次核对版本和累计账单 |
| 浏览器验收 | 在无头 Chrome 里点击按钮、断言文字并检查前后截图。正确断言通过，错误断言被拒绝 |
| 旧版记录 | 使用旧库副本核对两条任务、版本差异和六次调用的统计。未迁移 Electron 未完成的任务或授权 |

真实模型验收使用独立的本地样本仓库。自动操作在隐藏测试版完成，最终测试版的两个后端和正式包逐字节一致。正式版仍需人工确认相应操作。供应商未返回 token 数量，账单保留未知值。其他供应商只做协议模拟测试。未逐一实测所有严格断网环境或突然断电情形。

## 复核入口

- [工作流、中断恢复和累计账单](../internal/engine/flow_windows_test.go)
- [正式后端启动和退出](../worker/runtime_windows_test.go)
- [浏览器操作及反例](../webcheck/headless_windows_test.go)
- [模型协议模拟](../internal/providers/providers_windows_test.go)
- [Git、审阅与合并记录核对](../cmd/nice-accept/verify_windows.go)

已安装 Chrome 或 Edge 的 Windows 环境可以单独运行下列检查。测试使用本机临时页面，不需要模型账号。

```powershell
$env:NICE_ALLOW_LIVE_MODELS = '0'
$env:NICE_TEST_HEADLESS_BROWSER = '1'
go test -count=1 -run TestHeadless ./webcheck
```
