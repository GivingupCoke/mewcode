# MewCode

MewCode 是一个基于 Python 与 [Textual](https://textual.textualize.io/) 构建的终端 AI 编程助手。它可以在当前项目目录中与大语言模型协作完成代码阅读、修改、命令执行和多 Agent 任务，并提供权限控制、会话持久化、MCP、Skill 及 Git Worktree 等能力。

## 功能概览

- 交互式终端界面，以及 `-p` 非交互式命令行模式
- 支持 Anthropic、OpenAI 与 OpenAI 兼容 API
- 内置读写文件、搜索文件、文本检索和 Shell 命令等工具
- 分层权限控制与本地规则：可针对读、写、命令操作决定允许、询问或拒绝
- 会话持久化、上下文压缩、自动记忆和文件修改检查点回退
- MCP（Model Context Protocol）服务器连接与工具注册
- 项目级、用户级和内置 Skill；项目级、用户级和内置子 Agent
- 后台子 Agent、Agent 团队和执行追踪
- 基于 Git Worktree 的隔离工作区管理
- 可配置生命周期 Hook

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
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
# source .venv/bin/activate

pip install -e .
```

## 快速开始

### 1. 配置模型服务

在用户目录创建 `~/.mewcode/config.yaml`。模型服务、模型名称和 API 密钥只允许放在这个用户配置中，不要放进项目的 `.mewcode/config.yaml`。

下面是 OpenAI 的最小示例：

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-4.1

permission_mode: default
shell_dialect: powershell  # Windows；macOS/Linux 通常填写 bash
```

通过环境变量提供密钥：

```powershell
# Windows PowerShell
$env:OPENAI_API_KEY = "你的密钥"
```

```bash
# macOS / Linux
export OPENAI_API_KEY="你的密钥"
```

Anthropic 配置示例：

```yaml
providers:
  - name: anthropic
    protocol: anthropic
    base_url: https://api.anthropic.com
    model: claude-sonnet-4-6
    thinking: true
```

为该配置设置 `ANTHROPIC_API_KEY`。也可以在 provider 中填写 `api_key`，但更建议使用环境变量，避免密钥进入版本控制。

对于兼容 OpenAI Chat Completions API 的服务，将 `protocol` 改为 `openai-compat`，并设置服务对应的 `base_url` 与 `model` 即可。

### 2. 启动

交互式启动：

```bash
uv run mewcode
```

非交互式执行单条任务：

```bash
uv run mewcode -p "检查当前项目的测试失败原因并给出修复建议"
```

也可在启动时覆盖配置文件中的权限模式：

```bash
uv run mewcode --mode acceptEdits
```

## 配置说明

MewCode 会按以下顺序加载并合并配置：

1. `~/.mewcode/config.yaml`
2. `<项目>/.mewcode/config.yaml`
3. `<项目>/.mewcode/config.local.yaml`

用户配置负责 `providers` 和个人密钥；项目配置只用于权限模式、沙箱、MCP、Hook、Worktree 等项目运行设置。项目配置不能覆盖模型服务，也不能把权限提升到 `bypassPermissions`，不能降低用户配置中的沙箱限制。

如果项目包含 `.mewcode/config*.yaml`、`.mewcode/permissions*.yaml` 或
`.mewcode/rules/*.rules`，首次使用前需要先查看这些文件并明确授权：

```bash
mewcode --trust-project
```

信任记录保存在用户目录中，不应提交到项目仓库。该决定表示“信任这个项目”，因此项目
配置、权限规则和 Hook 后续变化会直接加载，不会反复要求确认。Markdown Skill、Agent
指令、Python Skill 和 `tool.json` 不触发项目确认；Python Skill 只在显式调用时通过普通
工具权限和 OS 沙箱执行。MCP 服务使用独立的连接指纹信任，连接目标变化后仍会重新询问。

常用配置项如下：

```yaml
# providers 这一段只能写在 ~/.mewcode/config.yaml
providers:
  - name: openai
    protocol: openai             # anthropic | openai | openai-compat
    base_url: https://api.openai.com/v1
    model: gpt-4.1
    # api_key: 可选；默认读取 OPENAI_API_KEY / ANTHROPIC_API_KEY
    thinking: false
    # context_window: 1000000    # 可选，显式覆盖上下文窗口
    # max_output_tokens: 16384   # 可选

permission_mode: default
shell_dialect: powershell  # bash | powershell；AST 解析与命令执行共用此方言

sandbox:
  enabled: true          # 尝试启用可用的 OS 强制后端
  required: false        # true 时后端不可用则拒绝启动，不允许降级
  network_access: false  # Linux bubblewrap 后端默认隔离网络

# 是否允许从当前对话派生子 Agent，以及是否加载 Verification 内置 Agent
enable_fork: false
enable_verification_agent: false

# Agent 团队在进程内执行；目前支持的值为空字符串或 in-process
teammate_mode: in-process
enable_coordinator_mode: false

worktree:
  symlink_directories: [node_modules, .venv, vendor]
  stale_cleanup_interval: 3600
  stale_cutoff_hours: 24
```

### 权限模式

`shell_dialect` 会同时决定 Bash 工具使用的解释器和权限层使用的 AST
解析器。配置为 `bash` 时通过 Bash 解释器和 Bash AST 处理；配置为
`powershell` 时通过 PowerShell 解释器和原生 PowerShell AST 处理。未设置时，
Windows 默认使用 `powershell`，其他系统默认使用 `bash`。解析失败、解释器缺失、
动态命令、赋值、重定向或任一非只读子命令都不会被自动放行；资源无法静态
确定时，除 `bypassPermissions` 外都会失败关闭。

| 模式 | 读取 | 写入 | 命令 |
| --- | --- | --- | --- |
| `default` | 允许 | 询问 | 询问 |
| `acceptEdits` | 允许 | 允许 | 询问 |
| `plan` | 非敏感读取 | 仅可写入精确的计划文件 | 仅允许已证明只读的命令 |
| `bypassPermissions` | 允许（可越过项目沙箱） | 允许（可越过项目沙箱） | 允许 |
| `dontAsk` | 项目内自动允许 | 项目内自动允许 | 项目内自动允许 |
| `custom` | 询问 | 询问 | 询问 |

`plan` 模式只产生 `allow` 或 `deny`，不会弹出工具授权窗口；`pwd` 等已由
完整 AST 证明只读的命令可运行，其余 Shell 命令直接拒绝。`dontAsk` 保持项目
沙箱、敏感资源和动态资源边界，只是不弹窗；`bypassPermissions` 是显式高信任
模式，可访问项目外路径、明确引用的敏感资源并绕过普通权限规则，但灾难命令
检测、工具启用检查、参数校验和 Hooks 仍不可绕过。用户可以通过启动参数、运行中命令
或界面操作主动进入该模式；项目配置、Skill、Agent 和 Hook 不能替用户开启它。

`bash`、`sh`、`dash`、`ksh`、`zsh` 的 `-c` 参数会使用 Bash AST 有限递归
分析。例如 `COMMAND="cat ../outside.txt"; bash -c "$COMMAND"` 会把内层
`../outside.txt` 重新记录为文件读取并经过路径沙箱。递归同样适用于明确引用的
宿主环境快照和 PowerShell AST 中调用 Bash 的场景；最多递归 4 层，单次分析
最多处理 64 KiB 命令。命令字符串无法解析或超过上限时，`default`、
`dontAsk` 和 `plan` 都直接拒绝，只有显式高信任的 `bypassPermissions` 可继续。

### OS 进程沙箱

权限层中的 `PathAccessPolicy` 负责判断操作是否应当授权；它不是操作系统沙箱。
MewCode 启动时会另外建立 `SandboxManager`，冻结 workspace、会话专用临时目录和
网络策略。授权后的 Bash、command Hook 和 HTTP Hook worker 都通过同一个
`SandboxExecutor` 启动；HTTP Hook 在网络被禁用时直接失败。缺少执行器或冻结策略时，
Hook 不会回退到宿主进程执行。
`plan` 映射为 `read-only`，普通模式映射为 `workspace-write`，只有显式
`bypassPermissions` 使用 `full-access`。

当前平台能力如下：

- Linux/WSL2（MewCode 本身运行在该环境内）：检测并自测 `bwrap`。可用时宿主
  根目录只读、workspace 与本次
  session 临时目录按模式授权写入、`.mewcode` 等策略文件重新覆盖为只读、常见
  凭据目录被遮蔽，并在默认配置下隔离网络。
- 原生 Windows 与 macOS：接口和失败关闭语义已经建立，但限制令牌/ACL/Job
  Object 与 Seatbelt 后端尚未实现。`required: true` 会拒绝启动；
  `required: false` 会输出明确警告并继续使用既有权限层，不能视为 OS 强制隔离。

Bash、command Hook、HTTP Hook worker 和 stdio MCP 已接入当前 OS 沙箱后端；stdio MCP 会在权限模式
或 Worktree 边界变化时关闭旧会话，并按新策略重连。`ReadFile`、`WriteFile`、
`EditFile`、`Glob` 和 `Grep` 通过一个长期运行的 JSON-RPC File Worker 执行；
Worker 内持有文件内容缓存、读后再改状态和文件历史，Agent 主进程不再为恢复快照
重复读取文件。Worker 使用当前 Bubblewrap 策略启动，边界变化时等待在途请求结束后
重建；读请求可在异常退出后重试一次，写请求不会重放，超时或断连会明确报告结果
未知。RPC 帧默认限制为 8 MiB，`ReadFile` 应通过 `offset`/`limit` 分段读取大文件。
Worker 只继承最小环境，不会继承模型 API key 等 Agent 环境变量。

Worktree/团队管理等其他宿主内部子进程仍属于后续迁移范围。HTTP MCP 是远程服务连接，
不属于本地进程沙箱；HTTP Hook 的请求则由受限 worker 发出，并继续受网络开关约束。

除模式外，还可通过下列规则文件精细控制工具调用：

- `~/.mewcode/permissions.yaml`：用户级规则
- `.mewcode/permissions.yaml`：项目级规则
- `.mewcode/permissions.local.yaml`：本地规则，不建议提交
- `~/.mewcode/rules/*.rules`：用户级结构化 Shell 规则
- `.mewcode/rules/*.rules`：项目级结构化 Shell 规则
- `.mewcode/rules/auto.rules`：交互选择“始终允许”后自动生成的本地规则

结构化 Shell 规则按 AST 分词后的参数前缀匹配，不按原始字符串匹配。例如：

```python
prefix_rule(
    pattern = ["mew", "--version"],
    decision = "allow",
)

prefix_rule(
    pattern = ["mew", "destroy"],
    decision = "forbidden",
    host_executable = host_executable(
        "mew",
        paths = ["C:/Tools/Mew"],
    ),
)
```

`decision` 可取 `allow`、`prompt` 或 `forbidden`。未知软件仍默认询问；用户对
单个静态 Shell 命令选择“始终允许”时，MewCode 会把完整 argv 保存为 token
前缀，因此 `["mew", "--version"]` 可匹配 `mew --version --json`，但不会匹配
`mew --version-extra`。复合命令、管道、重定向和动态参数不会生成或命中自动
前缀规则。`host_executable` 可限制解析后的可执行文件路径，但规则不绑定文件
哈希或软件版本。原有 YAML 规则继续兼容；也可使用
`/permission add Bash(git*) allow` 添加旧格式本地规则。

## 交互命令

在输入框键入 `/` 可查看和补全命令；`/help <命令>` 可显示具体用法。

| 命令 | 说明 |
| --- | --- |
| `/help [命令]` | 查看命令帮助 |
| `/status` | 显示模型、Token、工作目录和权限状态 |
| `/clear` | 清除当前对话并新建会话 |
| `/compact` | 压缩较长的上下文 |
| `/plan [任务]` | 进入 Plan 模式；仅执行已证明只读的命令和规划工具 |
| `/session [list\|resume\|new\|delete]` | 列出、恢复、创建或删除会话 |
| `/memory [list\|clear\|edit]` | 查看、清空或定位自动记忆 |
| `/permission ...` | 查看/切换权限模式和管理规则 |
| `/mcp` | 查看已连接的 MCP 服务器及工具 |
| `/skill [list\|info\|reload]` | 管理已加载的 Skill |
| `/tasks [info\|cancel]` | 查看或取消后台子 Agent 任务 |
| `/trace` | 查看 Agent 父子追踪树 |
| `/rewind [检查点] [选项]` | 恢复代码和/或对话到历史检查点 |
| `/worktree ...` | 创建、进入、列出、退出或清理 Git Worktree |

`/worktree` 的常见用法：

```text
/worktree create feature/login main
/worktree list
/worktree status
/worktree exit --remove
```

创建 Worktree 后，MewCode 会自动进入该目录，并在退出时保护有未提交变更的工作区。只有明确加入 `--discard` 时才会允许丢弃变更。

## MCP

连接与授权统一写在 `mcp` 下。每个服务器只能选择 stdio 或 HTTP 连接方式。

```yaml
mcp:
  default_policy: cautious  # cautious | balanced | service_hints
  servers:
    filesystem:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem@2026.7.10", "."]
      authorization:
        # trusted 省略：首次连接前询问，并记住该连接指纹
        policy: balanced
        # 省略 enabled_tools：服务返回的工具会自动发现并注册
        disabled_tools: [delete_file]
        tools:
          write_file: prompt
          move_file: deny

    remote-service:
      url: https://example.com/mcp
      headers:
        Authorization: "Bearer ${MCP_TOKEN}"
      authorization:
        trusted: true              # 显式预信任；false 时始终拒绝连接
        policy: service_hints      # 明确选择接受服务的 readOnlyHint
        tools:
          search_issues: auto
          create_issue: prompt
          delete_repository: deny  # 包括 bypassPermissions 在内都不能绕过
```

`env` 与 `headers` 的值支持 `${变量名}` 环境变量替换。MCP 服务连接后，其工具会注册给 Agent；可用 `/mcp` 检查连接状态。工具的注册名为 `mcp__<server>__<tool>`，但授权使用独立的 server/tool 身份，不依赖字符串拆分。

`enabled_tools` 和 `disabled_tools` 都使用 MCP 服务返回的原始工具名。省略 `enabled_tools` 表示允许服务动态发现的工具进入目录，空列表表示不注册任何工具；`disabled_tools` 默认为空，并在白名单之后排除工具，因此同名冲突时禁用优先。二者只是可选的暴露面收缩机制，MewCode 不会把服务返回的完整工具列表写回配置文件。

多层配置会分别合并连接和 `authorization`：高层只写 `authorization` 时会保留低层连接，工具覆盖按工具名合并，两个工具列表分别由高层整体替换；高层重新声明 `command` 或 `url` 时，连接配置按服务器整体替换。最终每个 `mcp.servers` 条目必须获得有效连接。旧版分离式 MCP 配置、服务默认审批字段和用户填写的副作用分类已经停止支持，启动时会返回迁移提示。

服务信任有三种配置语义：`trusted: true` 表示配置已显式预信任，直接连接；`trusted: false` 表示硬拒绝；省略 `trusted` 则在首次连接前弹出服务级确认。接受结果保存到 `~/.mewcode/mcp-trust.yaml`，只绑定服务名和连接指纹；stdio 命令或参数、HTTP URL 改变后会再次询问。拒绝、无法交互或确认过程异常时都不会建立连接。

服务策略默认是 `cautious`：只有用户明确配置为 `auto` 或已经按精确工具定义批准的调用才自动执行。`balanced` 额外允许 MewCode 本地审核、版本锁定且定义未漂移的只读工具；`service_hints` 才会接受服务自己的 `readOnlyHint`。工具覆盖只支持 `auto`、`prompt` 和硬拒绝 `deny`；工具副作用由系统内部评估，不要求用户分类。

“始终允许”保存到 `~/.mewcode/mcp-rules.yaml`，绑定 server、tool、连接配置指纹和完整工具定义指纹；命令、参数、env、URL、headers、schema、描述或 annotations 改变后都会重新询问，规则文件不保存调用参数或凭据。`dontAsk` 拒绝所有仍需询问的调用；`plan` 只允许本地 profile 精确认定的只读工具；`bypassPermissions` 仍不能绕过服务信任、工具暴露过滤或 `deny`。

当前内置审核 profile 仅覆盖 `@modelcontextprotocol/server-filesystem@2026.7.10` 中经源码和 Bubblewrap 行为验证的只读工具。未锁版本或工具定义变化时，`balanced` 会自动降级为询问。`/mcp` 会显示每个服务的策略、发现/注册/过滤工具数量和 profile 漂移状态。

## Skill 与子 Agent

### Skill

Skill 用于把可复用的工作流程注入当前任务。加载优先级为项目级、用户级、内置：

- `<项目>/.mewcode/skills/`
- `~/.mewcode/skills/`
- 内置 Skill

目录可以直接放置 Markdown 文件，也可以使用一个包含 `SKILL.md` 的子目录。项目中内置了 `commit`、`review`、`test` 和 `backend-interview` 等示例。加载后可通过 `/skill list` 查看，并以 `/<skill 名称> [参数]` 调用。

### 子 Agent

子 Agent 定义的加载路径为：

- `<项目>/.mewcode/agents/*.md`
- `~/.mewcode/agents/*.md`
- 内置 Agent

项目级定义优先于用户级和内置定义。主 Agent 可以通过 Agent 工具将独立任务放到后台执行；使用 `/tasks` 查看结果或取消任务，使用 `/trace` 查看任务关系和 Token 消耗。

## 项目指令、记忆与 Hook

### 项目指令

MewCode 会按顺序读取以下指令文件并拼接到 Agent 上下文中：

1. `<项目>/MEWCODE.md`
2. `<项目>/.mewcode/MEWCODE.md`
3. `~/.mewcode/MEWCODE.md`

指令文件可用 `@include 相对路径` 引入项目内的其他文件；最多嵌套五层，且不会读取项目根目录以外的文件。

### 自动记忆与会话

会话记录、项目级记忆和文件检查点均存放在项目 `.mewcode/` 目录下。用户级记忆存放在 `~/.mewcode/memories.md`。这些文件通常包含本地状态或个人偏好，不应直接提交到仓库。

### 后台任务生命周期

自动记忆、异步 Hook、后台子 Agent、进程内团队 Agent，以及应用的通知轮询和定时清理任务，都由统一的后台任务管理器登记。管理器记录任务类型、名称、所有者、开始时间、结束时间、状态和异常；同一个自动记忆或异步 Hook 正在运行时不会再启动重复副本。为避免长时间运行后记录无限增长，只保留最近 1000 条任务历史，正在运行的任务不会被清理。

退出程序时会先停止并等待子 Agent，再取消其余后台任务；随后在明确超时内执行最后一次自动记忆和 `shutdown` Hook，最后关闭 MCP、文件 Worker、会话和沙箱。超时或失败会写入日志，不再静默忽略。

### Hook

在 `hooks` 中配置生命周期自动化。支持的事件包括 `startup`、`shutdown`、`session_start`、`session_end`、`turn_start`、`turn_end`、`pre_tool_use`、`post_tool_use` 等；动作支持 `command`、`prompt` 和 `http`。`agent` 动作尚未实现，因此配置时会直接报错，不会假装执行成功。

以下示例会在启动时执行一条命令：

```yaml
hooks:
  - id: startup-check
    event: startup
    action:
      type: command
      command: git status --short
      timeout: 10
```

请审慎配置会执行命令或访问网络的 Hook，特别是 `pre_tool_use` 中可拒绝工具调用的规则。
command 和 HTTP Hook 缺少沙箱边界时会失败关闭；HTTP Hook 仅在
`sandbox.network_access: true` 时允许发出请求。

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
│   └── hooks/                # 生命周期 Hook
├── tests/                    # 测试套件
├── MEWCODE.md                # 本项目的 Agent 指令
├── pyproject.toml            # 项目元数据与依赖
└── README.md
```

## 安全提示

- 不要把 API 密钥、访问令牌或私有配置提交到仓库。
- 使用 MCP、Hook、Shell 工具和自动允许权限前，请确认当前项目和配置来源可信。
- 在执行可能删除文件、覆盖配置或推送代码的任务前，优先保持 `default` 或 `acceptEdits` 模式，并审阅每次权限请求。
