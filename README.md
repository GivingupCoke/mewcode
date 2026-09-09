# MewCode

MewCode 是一个使用 Python 构建的终端 AI 编程助手。它可以在当前项目目录中与大语言模型协作完成代码阅读、修改、命令执行和多 Agent 任务，并提供权限控制、会话持久化、MCP、Skill 及 Git Worktree 等能力。

## 功能概览

- 追加式交互终端、内联 Slash 菜单、多行输入和可配置状态栏，以及 `-p` 非交互式命令行模式
- 支持 Anthropic、OpenAI 与 OpenAI 兼容 API
- 内置读写文件、搜索文件、文本检索和 Shell 命令等工具
- 分层权限控制与本地规则：可针对读、写、命令操作决定允许、询问或拒绝
- 会话持久化、上下文压缩、自动记忆和文件修改检查点回退
- 交互式入口支持 MCP（Model Context Protocol）服务器连接与工具注册
- 项目级、用户级和内置 Skill；项目级、用户级和内置子 Agent
- 后台子 Agent、Agent 团队和执行追踪
- 基于 Git Worktree 的隔离工作区管理
- 可配置生命周期 Hook

## 技术架构

MewCode 当前使用 LangChain 1.x 的 `create_agent()` 构建标准 Agent 循环，底层由
LangGraph 负责状态编排、流式运行、检查点持久化和可恢复中断。项目没有在生产入口中
手写 `StateGraph`；权限、Hook、沙箱、文件历史、Skill 和多 Agent 等产品能力由 MewCode
自己的中间件与运行时封装接入 LangGraph。

可以把主要分层理解为：

```text
ChatModel ─────────────┐
ToolRegistry 适配器 ─────┤→ LangChain create_agent() → LangGraph 运行时
MewCode 安全中间件 ─────┘              ↑                 ↓
                                  LangChainRuntimeAgent 外层调度
                                             ↓ RuntimeEvent
                                        CLI / 交互终端
```

## 环境要求

- Python 3.11 或更高版本
- 一个可用的 Anthropic、OpenAI 或兼容 API 密钥
- Git（使用 Worktree 功能时必需）

推荐使用 [uv](https://docs.astral.sh/uv/) 管理依赖。

## 安装

在项目根目录执行：

```bash
uv sync
```

或使用 `pip`：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活虚拟环境。

## 快速开始

### 1. 配置模型服务

在用户目录创建 `~/.mewcode/config.yaml`。`providers` 只能写在该用户配置中，不能写入项目的 `.mewcode/config.yaml`。OpenAI 最小配置如下：

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-4.1
    api_key: 你的密钥  # 也可以省略，改用 OPENAI_API_KEY

permission_mode: default
shell_dialect: bash
max_iterations: 50  # 主 Agent 每个用户请求最多调用模型的次数
```

密钥推荐通过环境变量提供，避免在文件中保存明文密钥：

```bash
export OPENAI_API_KEY="你的密钥"
```

Windows PowerShell 使用 `$env:OPENAI_API_KEY = "你的密钥"`。Anthropic 使用
`ANTHROPIC_API_KEY`；OpenAI 兼容服务需将 `protocol` 设为 `openai-compat`，
并填写对应的 `base_url` 和 `model`。

### 2. 启动

交互式启动：

```bash
uv run mewcode
```

交互界面会把历史输出保留在普通终端滚动区，只更新底部的输入框、Slash 菜单和状态栏。输入 `/` 可打开命令菜单；使用方向键选择，按 `Tab` 补全。`Enter` 提交当前输入，支持 Kitty 键盘协议的终端可用 `Shift+Enter` 插入换行，`Ctrl+J` 是兼容性更好的换行方式。Windows Terminal 1.24 需要为 `Shift+Enter` 配置 `sendInput` 映射，也可以升级到 1.25 或更高版本。

非交互式执行单条任务：

```bash
uv run mewcode -p "检查当前项目的测试失败原因并给出修复建议"
```

`-p` 非交互入口当前不初始化 `MCPManager`，因此不会注册 MCP 工具。

也可在启动时覆盖配置文件中的权限模式：

```bash
uv run mewcode --mode acceptEdits
```

## 开发与测试

执行测试：

```bash
uv run pytest
```

项目使用 `pyproject.toml` 定义构建与依赖。安装为可编辑包后，命令入口为：

```bash
mewcode --help
```

## 目录结构

```text
mewcode/
├── mewcode/                 # 应用源码
│   ├── commands/             # Slash 命令及补全
│   ├── tools/                # Agent 可调用工具
│   ├── agents/               # 子 Agent 定义与运行管理
│   ├── teams/                # Agent 团队协作
│   ├── worktree/             # Git Worktree 管理
│   ├── mcp/                  # MCP 客户端与工具包装
│   ├── permissions/          # 权限模式、规则和路径访问策略
│   ├── sandbox/              # 进程执行器、运行时策略和 OS 后端
│   ├── file_worker/          # Bubblewrap 内长期文件 Worker 与 JSON-RPC 客户端
│   ├── skills/               # Skill 加载和执行
│   ├── memory/               # 记忆、会话和项目指令
│   ├── hooks/                # 生命周期 Hook
│   ├── langgraph_runtime/    # LangChain Agent、LangGraph 状态、流式适配和检查点
│   ├── runtime/              # 与 CLI/TUI 解耦的运行时协议和事件
│   ├── line_terminal.py      # 追加式终端、输入框和 Slash 菜单
│   └── statusline.py         # 运行时状态栏及配置选择器
├── tests/                    # 测试套件
├── MEWCODE.md                # 本项目的 Agent 指令
├── pyproject.toml            # 项目元数据与依赖
└── README.md
```

## 安全提示

- 不要把 API 密钥、访问令牌或私有配置提交到仓库。
- 使用 MCP、Hook、Shell 工具和自动允许权限前，请确认当前项目和配置来源可信。
- 在执行可能删除文件、覆盖配置或推送代码的任务前，优先保持 `default` 或 `acceptEdits` 模式，并审阅每次权限请求。
