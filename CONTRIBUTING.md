# 参与 MewCode 开发

[返回首页](README.md) · [提交问题](https://github.com/GivingupCoke/mewcode/issues) · [配置指南](guides/configuration.md)

## 报告问题

请写明操作系统、Python 版本、MewCode 提交版本、复现步骤、预期行为和实际结果。涉及模型时，请注明服务协议和模型名称。涉及权限时，请说明权限模式、沙箱是否生效以及是否在容器内运行。

分享前请检查终端截图和日志，移除密钥、私人路径和未公开的代码。不必上传整个 `.mewcode/` 目录。

## 本地验证

在仓库根目录使用 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。下面的任务板测试无需调用模型服务。

```bash
uv sync --locked
uv run pytest -q tests/test_team_task_board.py
```

修复缺陷时，建议先写一个能稳定复现问题的测试，再修改实现。按改动范围运行相关测试，完整测试和静态检查命令如下。

```bash
uv run pytest
uv run ruff check mewcode
uv run pyright
```

部分集成测试需要 Linux 和能正常工作的 Bubblewrap。请在提交说明里列出实际运行的检查和环境限制。涉及终端、PowerShell、路径或子进程的改动，请补充对应平台的验证结果。

## 源码导览

从终端输入一条请求后，LangChain 和 LangGraph 负责模型循环和状态管理。MewCode 将工具调用接入统一的权限、审批、沙箱和事件处理流程。排查工具行为时，可以先[查看工具参数](guides/configuration.md#自动化与排查)，再跟踪实际执行路径。

| 想了解的行为 | 从这里开始 |
| --- | --- |
| 启动流程、命令行参数和追踪记录查询 | [`__main__.py`](mewcode/__main__.py) |
| 交互输入、命令菜单、终端输出和窗口缩放后的历史重绘 | [line_terminal.py](mewcode/line_terminal.py) |
| 模型调用与会话推进 | [graph.py](mewcode/langgraph_runtime/graph.py)、[agent.py](mewcode/langgraph_runtime/agent.py) |
| 工具调度、审批请求、规则保存和中断恢复 | [tools.py](mewcode/langgraph_runtime/tools.py) |
| 运行时组装、事件、后台任务、取消和执行记录 | [mewcode/runtime/](mewcode/runtime/) |
| 权限判定、系统沙箱和受限文件操作 | [permissions/](mewcode/permissions/)、[sandbox/](mewcode/sandbox/)、[file_worker/](mewcode/file_worker/) |
| 会话、长期记忆和文件历史 | [memory/](mewcode/memory/)、[filehistory/](mewcode/filehistory/) |
| 子助手、团队任务板和独立工作目录 | [agents/](mewcode/agents/)、[teams/](mewcode/teams/)、[worktree/](mewcode/worktree/) |
| 外部工具、技能和事件脚本 | [mcp/](mewcode/mcp/)、[skills/](mewcode/skills/)、[hooks/](mewcode/hooks/) |

如果所在版本已拆分上述模块，命令行参数和历史重绘分别在 `mewcode/cli.py` 和 `mewcode/terminal_transcript.py`。模型调用、工具审批和中断恢复分别在 `mewcode/langgraph_runtime/` 下的 `model_middleware.py`、`tool_approval.py` 和 `tool_recovery.py`。

## 提交改动

尽量让一次 Pull Request（合并请求）解决一个问题，把相关实现、测试和文档放在一起。描述用户可观察到的变化，附上复现步骤与验证结果。修改工具时，请同时检查串行和并行调用的权限、执行前后脚本及结果记录是否一致。

要评估端到端任务表现，请按需查阅[助手行为](evals/agent/README.md)、[编程任务](evals/coding/README.md)、[长期记忆](evals/memory/README.md)和[权限与隔离](evals/security/README.md)的评测文档。部分评测会调用付费模型或使用独立测试环境。
