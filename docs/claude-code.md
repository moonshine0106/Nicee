# Claude Code 接入与离线验证

Claude Code 目前是测试版。Nice 用本地模拟进程验证了消息交互和工作流。无需订阅、登录或填写密钥就可以跑这些测试。真实 CLI 版本兼容性、账号额度和第三方 API 仍待实测。

## 在桌面使用

1. 在本机配置好 Claude Code。若使用 CC Switch，先在外部切换好配置。Nice 不修改 CC Switch，也不保存或管理 API 密钥。
2. 进入工作流编辑器就会自动获取全局模型列表，绑定项目后会按项目配置重扫。需要立即刷新时点「CLI 状态 → 重新扫描 CLI」。Nice 通过 `claude --version`、`claude auth status --json` 和初始化握手读取版本、登录状态与模型列表。扫描不发送任务提示词。CLI 本身可能访问网络。
3. CLI 报告已登录且返回模型后，可在工作流节点选择 Claude Code。未安装、未登录、状态不明或列表为空时，自动选模会跳过它。已有预设保留原选择。列表里的别名可能由外部配置映射到其他模型，扫描结果不能证明接口能完成推理。

默认从系统路径或 Windows npm 安装目录查找 `claude`。可用 `NICE_CLAUDE_EXE` 指定入口，或用 `CLAUDE_CONFIG_DIR` 指定配置目录。桌面不会把宿主环境中的 `ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN` 直接传给工作进程。只在某个终端临时设置的密钥可能无法在桌面使用。

## 实现与测试

- [适配器](../nice/adapters/claude_code.py) 每轮独立启动一个 stream-json 进程。初始化后核对模型与档位，缺少档位列表时用 `off` 表示不传推理参数。取消、超时或结束时回收进程，不恢复旧会话。
- 只读节点开放 Read、Glob、Grep。写入节点在受管 Git 工作树中额外开放 Edit、Write、Bash。CLI 发来的工具请求走 Nice 现有审批流程。工具使用情况和用量随节点记录。
- 在仓库根目录运行 `python tests/run_parallel.py test_claude_code -v`。测试只使用 [模拟 Claude Code](../tests/fakes/fake_claude_code.py) 和模拟 OpenCode。跨提供方测试在临时仓库实际修改文件、执行 Python 断言、核对审阅提交并自动合并，再检查主分支内容和任务状态。
- 全量离线检查用 `python tests/run_parallel.py --all`。模拟进程仅用于测试，不随便携版发布。
