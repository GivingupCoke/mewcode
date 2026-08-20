# Project Instructions

## 项目概述

MewCode 是一个使用 Python 开发的终端 AI Coding Agent。项目支持多模型接入、工具调用、权限控制、Hooks、MCP、子 Agent、团队协作、会话记忆和 Git Worktree。完整的功能、安装和配置说明以 `README.md` 为准；本文件只维护 Agent 修改项目时必须了解的上下文和约束。

核心执行链为：

```text
用户请求
  → LLM 响应
  → 工具调用解析
  → pre_tool_use Hook 与权限检查
  → 工具执行
  → post_tool_use Hook
  → 工具结果返回模型
```

修改项目时必须保证：

- 串行和并行工具调用具有一致的权限检查、Hook 和执行语义，不得新增绕过统一工具生命周期的直接执行路径。
- Shell 权限分析和实际命令执行必须使用相同的 `shell_dialect`。
- Shell 命令只有在完整 AST 中的所有节点都能证明为只读时才允许自动放行；解析失败、动态调用或无法证明安全时默认请求用户确认。
- 专用工具参数和 Shell AST 中提取的文件路径、环境变量等资源必须进入同一授权链；路径沙箱、敏感资源和 Plan 模式上限不得被安全命令快速路径或 allow 规则绕过。
- 不得默认信任整个系统临时目录；如果工具需要写入项目外的临时文件，应创建并仅授权本次会话的专用目录。
- 修复缺陷时优先添加能够稳定复现问题的失败测试，再修改实现并运行与风险相匹配的回归测试。
- 不处理与当前任务无关的已有改动；如果测试受到项目既有失败阻塞，应明确区分本次回归结果和基线问题。

## 主要开发环境

MewCode 当前以本机 WSL2 中的 Linux 环境作为主要开发和验证环境；除非任务明确针对原生 Windows，否则默认在该环境中安装依赖、运行代码和执行测试。

- WSL 发行版为 `Ubuntu-24.04`，项目主仓库位于 WSL ext4 文件系统中的 `~/projects/mewcode`。
- 使用 WSL 内的 Linux Python 环境 `~/.venvs/mewcode`；`~/.local/bin/mewcode` 是当前用户的启动入口。不得在 WSL 中复用仓库内的 Windows `.venv`。
- WSL 已安装 Bubblewrap，用户配置 `~/.mewcode/config.yaml` 设置 `sandbox.enabled=true`、`sandbox.required=true`、`sandbox.network_access=false`。系统沙箱后端不可用或自检失败时必须失败关闭，不得静默降级为宿主进程执行。
- 运行 Python 测试时优先使用 `~/.venvs/mewcode/bin/python -m pytest ...`，并记录退出码和关键结果。
- Linux/WSL 是主要实现目标和完整回归环境，但项目仍需保持跨平台设计。涉及 PowerShell 方言、Windows 路径、编码、终端 UI 或子进程行为时，必须补充原生 Windows 定向验证。
- 原生 Windows 当前没有 restricted-token/ACL 或 AppContainer 运行时后端；Windows 上的路径检查和 Shell 静态分析不能被描述为 OS 级系统沙箱，也不能用 Linux Bubblewrap 测试结果代替 Windows 沙箱验证。
- 从 WSL 启动时必须使用 Linux 的 `python`/`mewcode`，不得调用 `python.exe` 等 Windows 可执行文件，否则平台会被识别为 Windows 并失去 Bubblewrap 强制隔离。
