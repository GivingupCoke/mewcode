# MewCode

MewCode 是一个使用 Python 构建的终端 AI 编程助手。它可以在当前项目目录中与大语言模型协作完成代码阅读、修改、命令执行和多 Agent 任务，并提供权限控制、会话持久化、MCP、Skill 及 Git Worktree 等能力。

## 功能概览

- 追加式交互终端、内联 Slash 菜单、多行输入和可配置状态栏，以及 `-p` 非交互式命令行模式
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
source .venv/bin/activate
pip install -e .
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活虚拟环境。

## 快速开始

### 1. 配置模型服务

在用户目录创建 `~/.mewcode/config.yaml`。`providers` 只能写在该用户配置中，不能写入项目的 `.mewcode/config.yaml`。

OpenAI 最小配置如下：

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-4.1
    api_key: 你的密钥  # 也可以省略，改用 OPENAI_API_KEY

permission_mode: default
shell_dialect: bash
```

密钥可以写在 provider 的 `api_key` 中，也可以通过环境变量提供：OpenAI 和 OpenAI 兼容服务读取 `OPENAI_API_KEY`，Anthropic 读取 `ANTHROPIC_API_KEY`。如果两者同时存在，优先使用 `api_key`。推荐使用环境变量，避免在文件中保存明文密钥。

```bash
export OPENAI_API_KEY="你的密钥"
```

Windows PowerShell 使用 `$env:OPENAI_API_KEY = "你的密钥"`。

使用 Anthropic 时，将 provider 改为：

```yaml
providers:
  - name: anthropic
    protocol: anthropic
    base_url: https://api.anthropic.com
    model: claude-sonnet-4-6
    # api_key: 你的密钥  # 也可以改用 ANTHROPIC_API_KEY
    thinking: true
```

对于兼容 OpenAI Chat Completions API 的其他服务，将 `protocol` 改为 `openai-compat`，并填写对应的 `base_url` 和 `model`。不要将包含密钥的用户配置提交到版本控制。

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

也可在启动时覆盖配置文件中的权限模式：

```bash
uv run mewcode --mode acceptEdits
```

## 配置说明

MewCode 会按以下顺序加载并合并通用配置：

1. `~/.mewcode/config.yaml`
2. `<项目>/.mewcode/config.yaml`
3. `<项目>/.mewcode/config.local.yaml`

用户配置是基础配置，可以设置 `providers`、个人密钥、权限模式、沙箱和 Worktree 等通用选项；MCP 连接和策略改为使用独立的 `mcp.yaml`，Hook 也使用独立的项目文件。每个用户 provider 包含默认 `model`，以及 `protocol`、`base_url`、`api_key` 等连接和凭据信息。项目配置只能通过 `provider_models`，按精确 `name` 为已经存在的用户 provider 替换 `model`；随后加载的 `.mewcode/config.local.yaml` 可以再次覆盖同名 provider 的模型。项目仍不能声明 `providers`，也不能在 `provider_models` 中填写连接、凭据或 `name`/`model` 之外的字段；它同样不能覆盖用户级 MCP 连接、把权限提升到 `bypassPermissions`，或降低用户配置中的沙箱限制。

例如，用户配置负责默认模型和完整连接：

```yaml
# ~/.mewcode/config.yaml
providers:
  - name: team-api
    protocol: openai-compat
    base_url: https://api.example.invalid/v1
    model: default-model
    # api_key: 可选；推荐改用环境变量
```

项目只覆盖已存在 provider 的模型，本地项目配置最后生效：

```yaml
# <项目>/.mewcode/config.yaml
provider_models:
  - name: team-api
    model: project-model

# <项目>/.mewcode/config.local.yaml
provider_models:
  - name: team-api
    model: local-model
```

如果项目包含 `.mewcode/config*.yaml`、`.mewcode/mcp*.yaml`、`.mewcode/permissions*.yaml` 或 `.mewcode/rules/*.rules`，首次使用前需要先查看这些文件并明确授权：

```bash
mewcode --trust-project
```

信任记录保存在 `~/.mewcode/trusted-projects.json`，不应提交到项目仓库。该决定表示“信任这个项目”，因此项目配置、MCP 声明和权限规则后续变化会直接加载，不会反复要求确认；记录中的文件哈希只用于审计变化，不是每次加载时重新确认的依据。Hook 不加入项目信任范围，而是每次会话按 Hook 自身的持久授权状态预检。Markdown Skill、Agent指令、Python Skill 和 `tool.json` 不触发项目确认；Python Skill 只在显式调用时通过普通工具权限和 OS 沙箱执行。MCP 服务仍有独立的首次连接确认，接受结果保存在全局的 `~/.mewcode/mcp-state.yaml`，并按服务名和连接指纹跨项目复用；连接目标变化后会重新询问。

下面是一份面向 Linux/WSL 的完整用户配置模板。默认使用环境变量提供模型密钥，并优先使用 Bubblewrap 沙箱；如果沙箱后端不可用，会警告后降级运行。不需要的可选部分可以直接删除。

```yaml
# =========================
# 模型服务
# =========================

# providers 只能写在用户配置 ~/.mewcode/config.yaml 中。
# 项目配置不能声明 providers，只能通过 provider_models 覆盖模型。
providers:
  - name: openai
    protocol: openai  # anthropic | openai | openai-compat
    base_url: https://api.openai.com/v1
    model: gpt-4.1
    # api_key: 可选；省略时读取 OPENAI_API_KEY
    thinking: false
    # context_window: 1000000
    # max_output_tokens: 16384

# 可选：其他 provider
#  - name: anthropic
#    protocol: anthropic
#    base_url: https://api.anthropic.com
#    model: claude-sonnet-4-6
#    # api_key: 可选；省略时读取 ANTHROPIC_API_KEY
#    thinking: true

# =========================
# 权限、Shell 和沙箱
# =========================

permission_mode: default
# default | acceptEdits | plan | bypassPermissions | dontAsk | custom

shell_dialect: bash
# Linux/macOS 使用 bash；原生 Windows 通常使用 powershell。

sandbox:
  enabled: true          # 决定是否启用 OS 沙箱
  required: false         # Bubblewrap 不可用或自检失败时警告并降级运行
  network_access: false  # 默认隔离网络

# =========================
# 子 Agent 和团队
# =========================

enable_fork: false
enable_verification_agent: false

teammate_mode: ""
# ""：交互式终端自动选择 tmux 或 iTerm2，非交互运行回退到进程内。
# in-process：始终在主 MewCode 进程内运行队友。
enable_coordinator_mode: false

# =========================
# Worktree
# =========================

worktree:
  symlink_directories:
    - node_modules
    - .venv
    - vendor
  stale_cleanup_interval: 3600
  stale_cutoff_hours: 24

# =========================
# MCP（可选）
# =========================

# MCP 不再写入 config.yaml；请使用 ~/.mewcode/mcp.yaml 或项目级 mcp*.yaml。

# Hook 不在 config.yaml 中配置；请使用项目文件
# <项目>/.mewcode/hooks/hooks.yaml。
```

`sandbox.required` 默认为 `false`：沙箱后端不可用时会警告并继续运行，但此时只有 MewCode 权限层生效，不能视为 OS 级强制隔离。如需后端不可用时拒绝启动，可将其改为 `true`。MCP 和 Hook 的完整语义见后续专门章节。

### 权限模式

`shell_dialect` 会同时决定 Bash 工具使用的解释器和权限层使用的 AST解析器。配置为 `bash` 时通过 Bash 解释器和 Bash AST 处理；配置为`powershell` 时通过 PowerShell 解释器和原生 PowerShell AST 处理。未设置时，Windows 默认使用 `powershell`，其他系统默认使用 `bash`。解析失败、解释器缺失、动态命令、赋值、重定向或任一非只读子命令都不会被自动放行；资源无法静态确定时，除 `bypassPermissions` 外都会失败关闭。

| 模式 | 读取 | 写入 | 命令 |
| --- | --- | --- | --- |
| `default` | 允许 | 询问 | 询问 |
| `acceptEdits` | 允许 | 允许 | 询问 |
| `plan` | 非敏感读取 | 仅可写入精确的计划文件 | 仅允许已证明只读的命令 |
| `bypassPermissions` | 允许（可越过项目沙箱） | 允许（可越过项目沙箱） | 允许 |
| `dontAsk` | 项目内自动允许 | 项目内自动允许 | 项目内自动允许 |
| `custom` | 询问 | 询问 | 询问 |

`plan` 模式只产生 `allow` 或 `deny`，不会弹出工具授权窗口；`pwd` 等已由完整 AST 证明只读的命令可运行，其余 Shell 命令直接拒绝。`dontAsk` 保持项目沙箱、敏感资源和动态资源边界，只是不弹窗；`bypassPermissions` 是用户显式选择的宿主级高信任模式：非 MCP 工具会绕过普通权限规则、路径限制、敏感资源限制和 MewCode 控制文件写保护，可以直接读写用户当前账号有权访问的文件。该模式仍保留灾难命令硬拦截、工具参数校验和 Hook schema 校验；MCP 仍独立执行服务信任、工具暴露过滤和 `deny` 策略。项目配置、Skill、Agent 和 Hook 不能替用户开启 `bypassPermissions`。

`bash`、`sh`、`dash`、`ksh`、`zsh` 的 `-c` 参数会使用 Bash AST 有限递归分析。例如 `COMMAND="cat ../outside.txt"; bash -c "$COMMAND"` 会把内层 `../outside.txt` 重新记录为文件读取并经过路径沙箱。递归同样适用于明确引用的宿主环境快照和 PowerShell AST 中调用 Bash 的场景；最多递归 4 层，单次分析最多处理 64 KiB 命令。命令字符串无法解析或超过上限时，`default`、`dontAsk` 和 `plan` 都直接拒绝。`bypassPermissions` 在灾难命令预检后跳过普通 AST 风险、资源路径和控制文件授权；灾难命令检测会另外递归展开常见 wrapper、嵌套 Shell、PowerShell script block 和 EncodedCommand，解析层级耗尽或编码异常时失败关闭。

### 内置工具

MewCode 的内置工具分为基础文件/Shell 工具、其他本地功能工具和团队协作工具；MCP 工具由外部服务动态注册，不列在下表中。`类别` 是权限模式使用的基础分类：`read` 表示通常不修改项目，`write` 表示修改文件，`command` 表示执行命令或改变运行状态。它不是对工具所有实际副作用的完整保证；例如 `Bash` 还会按每次命令的 Shell AST 再判断是否只读。

| 工具 | 类别 | 说明 | 注册场景 |
| --- | --- | --- | --- |
| `ReadFile` | `read` | 读取文件内容 | 基础工具 |
| `WriteFile` | `write` | 创建或覆盖文件 | 基础工具 |
| `EditFile` | `write` | 按精确文本替换文件内容 | 基础工具 |
| `Bash` | `command` | 执行 Bash/PowerShell 命令 | 基础工具 |
| `Glob` | `read` | 按 glob 查找文件 | 基础工具 |
| `Grep` | `read` | 按正则搜索文件内容 | 基础工具 |
| `LoadSkill` | `read` | 加载 Skill 指令 | 本地主 Agent |
| `LoadSkillTools` | `command` | 加载并执行 Skill 工具扩展 | 本地主 Agent |
| `ToolSearch` | `read` | 搜索可用工具 | 本地主 Agent/队友 |
| `AskUserQuestion` | `read` | 向用户提问；`read` 仅表示不会写项目文件 | 本地主 Agent |
| `ExitPlanMode` | `read` | 结束 Plan 模式并提交计划 | 本地主 Agent |
| `EnterWorktree` | `command` | 创建或进入 Git Worktree | 本地主 Agent |
| `ExitWorktree` | `command` | 离开或清理 Git Worktree | 本地主 Agent |
| `Agent` | `command` | 启动子 Agent | 本地主 Agent |
| `TeamCreate` | `command` | 创建 Agent 团队 | 本地主 Agent |
| `TeamDelete` | `command` | 删除 Agent 团队 | 本地主 Agent |
| `TaskCreate` | `command` | 创建团队任务 | 队友 |
| `TaskGet` | `read` | 查看团队任务详情 | 队友 |
| `TaskList` | `read` | 列出团队任务 | 队友 |
| `TaskUpdate` | `command` | 更新团队任务状态 | 队友 |
| `SendMessage` | `command` | 向团队成员发送消息 | 队友 |
| `SyntheticOutput` | `read` | 返回结构化输出 | 协调者模式 |

MCP 工具不属于上述本地内置工具。它们使用 `mcp__<server>__<tool>` 名称动态注册，并额外经过 MCP 服务信任、工具暴露过滤和工具身份策略检查。

#### 工具参数 Schema

本地内置工具使用 Pydantic `params_model` 定义参数，再自动生成发送给模型的 JSON Schema。工具本身的 `description` 说明整体用途；`properties` 中每个公开字段也包含非空 `description`，用于说明参数语义、默认行为和关键约束。例如 `SendMessage.message_type` 会列出支持的消息类型，Task 工具会说明 `blocks` 与 `blocked_by` 的依赖方向，`TeamCreate.team_name` 会说明实际名称可能被清洗或增加数字后缀。

##### LLM 如何选择并调用工具

模型每轮会收到当前已暴露工具的定义。不同 Provider 的外层格式略有差异，但核心信息一致；下面使用 Anthropic 的 `input_schema` 展示，OpenAI/OpenAI-compatible 对应字段名为 `parameters`：

```json
{
  "name": "ReadFile",
  "description": "Read a file and return its contents with line numbers.",
  "input_schema": {
    "type": "object",
    "properties": {
      "file_path": {
        "type": "string",
        "description": "Absolute or relative path to the file to read"
      },
      "offset": {
        "type": "integer",
        "default": 0,
        "description": "Line offset to start reading from (0-based)"
      }
    },
    "required": ["file_path"]
  }
}
```

模型通常按以下信息完成选择和参数生成：

1. 结合用户请求、系统指令以及工具顶层的 `name` 和 `description`，判断哪个工具与当前意图匹配，也可以选择不调用工具直接回答。这里只能从当前已经暴露的工具中选择；延迟工具需要先通过 `ToolSearch` 加载完整定义。
2. 选择工具后，读取参数 Schema 中每个字段的 `description`，理解字段的具体含义、使用场景和字段之间的关系。
3. `required` 列出调用时必须提供的字段；未列出的字段可以省略。`type`、`enum`、`const`、`minLength` 等提供机器可读约束，`default` 说明省略字段时的默认行为；`additionalProperties: false` 表示不接受 Schema 未声明的字段。
4. 模型生成结构化 tool call，包括工具名和参数对象。Schema 会提高生成正确调用的概率，但模型仍可能遗漏必填字段、使用非法枚举或选择不合适的工具。
5. MewCode 收到调用后使用 Pydantic 再次校验必填字段、类型、枚举和未知字段。校验通过后，调用还要依次经过 `pre_tool_use` Hook、权限与资源检查、沙箱执行和 `post_tool_use` Hook；因此 Schema 负责描述调用合同，不替代运行时安全边界。
6. 工具结果返回模型后，模型据此继续推理、调用其他工具或生成最终回答。

因此，`name` 和工具顶层 `description` 主要帮助模型决定“是否以及调用哪个工具”，字段 `description` 帮助模型决定“每个参数应该填写什么”，`required` 和其他 JSON Schema 关键字同时为模型提供约束，并由 MewCode 在执行前实际验证。

当前回归测试会枚举所有本地内置 `Tool` 的 `params_model`，并递归检查根属性、`$defs` 和内联嵌套对象；新增字段缺少说明时测试会失败。OpenAI/OpenAI-compatible 协议把这份 Schema 放在工具的 `parameters` 中，Anthropic 协议使用 `input_schema`。外部 MCP 工具的参数 Schema 由对应 MCP Server 提供，不属于本地完整性保证。

### OS 进程沙箱

权限层中的 `PathAccessPolicy` 负责判断操作是否应当授权；它不是操作系统沙箱。MewCode 启动时会另外建立 `SandboxManager`，冻结 workspace、会话专用临时目录和网络策略。普通模式下，授权后的 Bash、command Hook、HTTP Hook worker 和 File Worker 使用同一个 `SandboxExecutor` 与冻结策略；HTTP Hook 在网络被禁用时直接失败。缺少执行器或冻结策略时，Hook 不会自行回退到宿主进程执行。`plan` 映射为 `read-only`，普通模式映射为 `workspace-write`。显式 `bypassPermissions` 使用 `full-access` 策略：执行后端直接启动原始命令，不进入 Bubblewrap，不遮蔽敏感目录，也不重新挂载 MewCode 控制文件；仍使用会话专用临时目录，并允许网络访问。

当前平台能力如下：

- Linux/WSL2（MewCode 本身运行在该环境内）：检测并自测 `bwrap`。普通模式下宿主根目录只读，workspace 与本次 session 临时目录按模式授权写入，MewCode 控制文件重新覆盖为只读，常见凭据目录被遮蔽，并按配置决定是否隔离网络。`bypassPermissions` 不使用 Bubblewrap，文件和网络访问由当前用户账号的宿主权限决定。
- 原生 Windows 与 macOS：接口和失败关闭语义已经建立，但限制令牌/ACL/Job
  Object 与 Seatbelt 后端尚未实现。`required: true` 会拒绝启动；
  `required: false` 会输出明确警告并继续使用既有权限层，不能视为 OS 强制隔离。

Bash、command Hook、HTTP Hook worker 和 stdio MCP 都通过当前执行后端启动；stdio MCP 会在权限模式或 Worktree 边界变化时关闭旧会话，并按新策略重连。`ReadFile`、`WriteFile`、`EditFile`、`Glob` 和 `Grep` 通过一个长期运行的 JSON-RPC File Worker 执行；Worker 内持有文件内容缓存、读后再改状态和文件历史，Agent 主进程不再为恢复快照重复读取文件。普通模式下 Worker 使用当前 Bubblewrap 策略启动；`bypassPermissions` 下使用 full-access 原始进程边界。边界变化时会等待在途请求结束后重建；读请求可在异常退出后重试一次，写请求不会重放，超时或断连会明确报告结果未知。RPC 帧默认限制为 8 MiB，`ReadFile` 应通过 `offset`/`limit` 分段读取大文件。Worker 只继承最小环境，不会继承模型 API key 等 Agent 环境变量。

团队 Agent 支持两种运行方式。`teammate_mode: in-process` 强制在主 MewCode 进程内运行；`teammate_mode: ""` 在交互式终端中自动选择 tmux 或 iTerm2，并为每个队友启动独立的 MewCode 进程，非交互运行则使用进程内模式。独立队友继承父 Agent 的权限上限：项目或 Agent 定义不能把普通父会话提升为 `bypassPermissions`；非 `bypassPermissions` 启动要求已有强制 OS 沙箱，后端不可用时失败关闭，不会静默回退到未隔离进程。只有父会话本身由用户显式设为 `bypassPermissions` 时，独立队友才以 full-access 启动。

Linux/WSL 的非 bypass 独立队友进程目前由外层 Bubblewrap 限制可写目录和敏感文件读取。由于该宿主进程需要连接模型 API，外层网络命名空间保持可用；当前 Bubblewrap 环境又不能可靠嵌套第二层完整 Bubblewrap，因此不能把 `sandbox.network_access: false` 描述为对独立队友内部所有子进程都已完成 OS 级断网。普通工具仍经过权限检查并受外层文件/进程边界约束，但网络隔离是当前明确边界。macOS 的 Seatbelt 后端尚未实现，所以非 `bypassPermissions` 的 iTerm2 独立进程会失败关闭。Worktree 管理等其他宿主内部子进程仍属于后续迁移范围。HTTP MCP 是远程服务连接，不属于本地进程沙箱；普通模式的 HTTP Hook 请求由受限 worker 发出并受网络开关约束，`bypassPermissions` 则使用允许网络的 full-access 边界。

### 信任与权限规则文件

模型服务和沙箱等通用运行配置写在 `config.yaml`；MCP 连接/策略与 MCP 运行时授权状态分别保存在独立文件中。它们的用途和维护方式如下：

| 文件 | 用途 | 维护者 |
| --- | --- | --- |
| `~/.mewcode/trusted-projects.json` | 记录用户已经信任的项目 | `mewcode --trust-project` 自动维护 |
| `~/.mewcode/mcp.yaml` | 用户级 MCP 连接与静态策略 | 用户手写 |
| `<项目>/.mewcode/mcp.yaml` | 可提交的项目 MCP 连接与静态策略 | 用户手写 |
| `<项目>/.mewcode/mcp.local.yaml` | 仅本机使用的项目 MCP 覆盖 | 用户手写 |
| `~/.mewcode/mcp-state.yaml` | MCP 服务信任和工具“始终允许”状态 | MewCode 内部原子维护 |
| `<项目>/.mewcode/permissions.yaml` | 可提交、供项目成员共用的普通工具规则 | 用户手写 |
| `<项目>/.mewcode/permissions.local.yaml` | 仅本机使用的项目普通工具规则 | 用户手写或交互授权生成 |
| `<项目>/.mewcode/rules/*.rules` | 项目级结构化 Shell 规则 | 用户手写 |
| `<项目>/.mewcode/rules/auto.rules` | 当前项目交互选择“始终允许”后生成的 Shell 规则 | MewCode 自动维护 |
| `<项目>/.mewcode/hooks/hooks.yaml` | 项目生命周期 Hook 静态配置 | 用户手写 |
| `~/.mewcode/hook-state.yaml` | Hook 持久授权（绑定项目、Hook ID 和 Hook 指纹） | MewCode 内部原子维护 |

项目中的 `config*.yaml`、`mcp*.yaml`、`permissions*.yaml` 和 `rules/*.rules` 属于项目信任范围。首次加载这些文件前应先审查内容，再在项目根目录执行 `mewcode --trust-project`。Hook 配置不属于项目 trust；它由 Hook 权限预检保护。权限规则不再从用户目录加载。`mcp-state.yaml` 和 `hook-state.yaml` 是内部状态文件，不应手工创建或修改。

#### 项目信任记录：`trusted-projects.json`

该文件是合法 JSON，不能写注释。下面是 MewCode 自动生成的结构示例：

```json
{
  "version": 2,
  "projects": {
    "/home/user/projects/example": {
      "manifest_hash": "sha256 摘要的十六进制内容",
      "files": {
        ".mewcode/config.yaml": "该文件的 SHA-256 摘要",
        ".mewcode/mcp.yaml": "该文件的 SHA-256 摘要",
        ".mewcode/permissions.yaml": "该文件的 SHA-256 摘要",
        ".mewcode/rules/default.rules": "该文件的 SHA-256 摘要"
      }
    }
  }
}
```

| 字段 | 含义 |
| --- | --- |
| `version` | 存储格式版本；当前写入版本为 `2` |
| `projects` | 项目记录映射；键是解析后的项目绝对路径，值是该项目的信任记录 |
| `manifest_hash` | 信任时对全部项目配置和规则计算的总摘要，用于记录当时的整体状态 |
| `files` | 信任时参与检查的文件及其 SHA-256 摘要，用于审计新增、修改和删除的文件 |

`manifest_hash` 和 `files` 是变化审计基线。只要项目绝对路径仍有记录，普通文件修改不会自动撤销项目身份信任；每次工具调用仍会继续经过权限规则和沙箱。项目路径改变后会被视为另一个项目，需要重新执行信任命令。

#### 普通工具规则：`permissions.yaml`

项目共享和项目本地的两个 `permissions.yaml` 使用相同格式。文件顶层必须是规则列表，不能再包一层 `rules:`：

```yaml
# <项目>/.mewcode/permissions.yaml
# <项目>/.mewcode/permissions.local.yaml

- rule: "ReadFile(/home/user/projects/**)"
  effect: allow

- rule: "WriteFile(**/.env)"
  effect: deny

- rule: "Bash(git status*)"
  effect: allow
```

| 字段 | 可选值 | 含义 |
| --- | --- | --- |
| `rule` | `工具名(匹配模式)` | 指定工具和要匹配的内容；匹配模式使用 shell 风格通配符，如 `*`、`?` 和 `**` |
| `effect` | `allow`、`deny` | 匹配后允许或拒绝调用；其他值会被忽略 |

`Bash` 先按完整命令文本匹配以兼容旧规则，但旧式 `allow` 只有在 Shell AST 能证明它是单个静态、无重定向且无复杂结构的命令时才生效；解析失败、动态表达式、重定向、管道或命令列表都会跳过该 `allow`，继续执行普通权限判定。旧式 `deny` 仍按原始文本匹配，以便在 AST 缺失或复杂时失败关闭。需要按参数 token 精确授权 Bash 时，应使用下面的结构化 `*.rules`。`ReadFile`、`WriteFile`、`EditFile` 匹配 `file_path`；`Glob` 和`Grep` 匹配 `pattern`。路径是否能实际访问仍受项目边界、敏感资源策略和 OS 沙箱限制，`allow` 规则不会自动扩大沙箱范围。

规则按“项目本地 → 项目共享”检查，先匹配到的层级生效；同一文件或同一层级中靠后的匹配规则优先。项目共享文件可以提交，`permissions.local.yaml` 通常应加入 `.gitignore`。也可以使用 `/permission add Bash(git*) allow` 向项目本地文件添加一条旧格式规则。

`.mewcode/config*.yaml`、`.mewcode/permissions*.yaml` 和 `.mewcode/rules/*.rules` 可以按普通读取边界审查。在 `default`、`acceptEdits`、`plan`、`dontAsk` 和 `custom` 模式下，普通工具不得写入、删除、重命名或替换它们；用户在权限确认中选择 `Yes, and don't ask again for this pattern` 后，由权限系统内部写入项目本地规则，不经过普通工具调用。显式 `bypassPermissions` 会解除这层写保护，LLM 可以直接修改这些文件。

MCP 控制文件在普通模式下采用同一写保护：项目内 `mcp*.yaml` 可以按普通读取边界审查；用户级 `mcp.yaml`、`mcp-state.yaml` 及旧版状态文件仍受用户目录读取边界限制。普通模式下，项目文件由 OS 沙箱只读挂载，用户级状态只允许 MCP 权限系统内部的原子写入器更新。显式 `bypassPermissions` 会绕过这些文件保护，但不会绕过 MCP 服务信任、工具暴露过滤或工具级 `deny`。

#### 结构化 Shell 规则：`*.rules`

`.rules` 文件使用受限的 Python 风格 DSL，但不会作为 Python 代码执行。每个文件只能包含`prefix_rule(...)` 调用、字符串字面量、字符串列表和注释：

```python
# <项目>/.mewcode/rules/default.rules

prefix_rule(
    pattern = ["git", "status"],
    decision = "allow",
)

prefix_rule(
    pattern = ["git", "push"],
    decision = "prompt",
)

prefix_rule(
    pattern = ["mew", "destroy"],
    decision = "forbidden",
    host_executable = host_executable(
        name = "mew",
        paths = ["/usr/local/bin/mew", "/opt/mew/bin"],
    ),
)
```

| 字段 | 可选值 | 含义 |
| --- | --- | --- |
| `pattern` | 非空字符串列表 | 按 Shell AST 得到的参数前缀匹配；`["git", "status"]` 可匹配 `git status --short`，不按原始命令字符串匹配 |
| `decision` | `allow`、`prompt`、`forbidden` | 分别表示允许、询问和禁止 |
| `host_executable` | 可省略的 `host_executable(...)` | 限制命令只能来自指定宿主可执行文件或目录，防止同名程序从其他位置被调用 |
| `host_executable.name` | 非空字符串 | 预期的程序名；既可作为第一个位置参数，也可写成 `name = "..."` |
| `host_executable.paths` | 非空绝对路径列表 | 可以填写可执行文件绝对路径或目录绝对路径；目录只允许其直接包含的同名程序 |

前缀规则只匹配单个、静态、无重定向的完整 Shell 命令。对 `allow` 决策，`bash -c` 等 inline Shell 还必须递归满足同样的静态结构门槛；嵌套重定向、管道、复合命令、动态命令和无法解析的命令不会命中 `allow`。`prompt` 与 `forbidden` 保留按顶层 AST 命中的既有语义。`auto.rules` 使用同一格式，由 MewCode 自动去重写入；自动生成规则也拒绝递归复杂 inline Shell。除非排查问题，不建议手工编辑。`host_executable` 只约束解析后的程序路径，不校验文件哈希或软件版本。

#### MCP 运行时授权状态：`mcp-state.yaml`

用户首次允许连接 MCP 服务，或对 MCP 工具选择“始终允许”后，MewCode 会原子更新同一个用户级状态文件：

```yaml
version: 1
trusted_servers:
  - server: github
    server_fingerprint: sha256:0123456789abcdef
    decision: trust
allowed_tools:
  - server: github
    tool: create_issue
    server_fingerprint: sha256:0123456789abcdef
    tool_definition_fingerprint: sha256:fedcba9876543210
    decision: allow
```

| 字段 | 含义 |
| --- | --- |
| `version` | 存储格式版本；当前必须为 `1` |
| `trusted_servers` | 用户已经确认的 MCP 服务身份列表 |
| `allowed_tools` | 用户已经选择“始终允许”的 MCP 工具身份列表 |
| `server` | MCP 服务名 |
| `tool` | MCP 服务返回的原始工具名；仅工具条目包含 |
| `server_fingerprint` | MCP 连接配置指纹，保证规则只对获准的连接目标生效 |
| `tool_definition_fingerprint` | 完整工具定义指纹；仅工具条目包含 |
| `decision` | 服务条目必须为 `trust`，工具条目必须为 `allow` |

该文件不会保存 command、args、env、headers、实际调用参数或凭据。连接配置或工具定义变化后，旧状态不再匹配，调用会重新进入确认流程。服务信任和工具允许仍是两层独立检查。更新采用跨进程锁保护的读取—合并—原子替换，避免多个 MewCode 进程同时确认时丢失其中一条状态；POSIX 状态和锁文件使用 `0600`。

兼容旧版本时，只有在 `mcp-state.yaml` 不存在的情况下，MewCode 才读取 `~/.mewcode/mcp-trust.yaml` 和 `~/.mewcode/mcp-rules.yaml`。首次产生新的持久状态时会合并、去重并写入 `mcp-state.yaml`，但不会删除或改写旧文件；一旦新文件存在，旧文件不再参与判断。新文件损坏时失败关闭，也不会回退到旧状态。

## 交互命令

在输入框键入 `/` 可查看和补全命令；`/help <命令>` 可显示具体用法。

| 命令 | 说明 |
| --- | --- |
| `/help [命令]` | 查看命令帮助 |
| `/status` | 显示模型、Token、工作目录和权限状态 |
| `/clear` | 清除当前对话并新建会话 |
| `/compact` | 压缩较长的上下文 |
| `/plan [任务]` | 进入 Plan 模式；仅执行已证明只读的命令和规划工具 |
| `/do [任务]` | 退出 Plan 模式并切换到执行模式；可立即提交任务 |
| `/session [list\|resume\|new\|delete]` | 列出、恢复、创建或删除会话 |
| `/memory [list\|clear\|edit]` | 查看、清空或定位自动记忆 |
| `/permission ...` | 查看/切换权限模式和管理规则 |
| `/mcp` | 查看已连接的 MCP 服务器及工具 |
| `/skill [list\|info\|reload]` | 管理已加载的 Skill |
| `/statusline` | 选择、排序或隐藏状态栏项目 |
| `/tasks [info\|cancel]` | 查看或取消后台子 Agent 任务 |
| `/trace` | 查看 Agent 父子追踪树 |
| `/rewind [检查点] [选项]` | 恢复代码和/或对话到历史检查点 |
| `/worktree ...` | 创建、进入、列出、退出或清理 Git Worktree |

`/statusline` 的选择器使用上下方向键移动、左右方向键排序、`Space` 启用或隐藏项目、`Enter` 保存、`Escape` 取消。结果保存到 `~/.mewcode/statusline.yaml`；全部隐藏时不会保留空白状态栏。

`/worktree` 的常见用法：

```text
/worktree create feature/login main
/worktree list
/worktree status
/worktree exit --remove
```

创建 Worktree 后，MewCode 会自动进入该目录，并在退出时保护有未提交变更的工作区。只有明确加入 `--discard` 时才会允许丢弃变更。

## MCP

MCP 连接和静态策略使用独立文件，不再写入 `config.yaml`。加载顺序为用户级、项目共享、项目本地：

1. `~/.mewcode/mcp.yaml`
2. `<项目>/.mewcode/mcp.yaml`
3. `<项目>/.mewcode/mcp.local.yaml`

项目层可以新增服务或覆盖授权策略，但不能替换用户层已有同名服务的连接。每个服务器只能选择 stdio 或 HTTP 连接方式。

```yaml
version: 1
default_policy: cautious  # cautious | balanced | service_hints
servers:
  filesystem:
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem@2026.7.10", "."]
    authorization:
      policy: balanced
      # 省略 enabled_tools：服务返回的工具会自动发现并注册
      disabled_tools: [delete_file]
      tools:
        write_file: ask
        move_file: deny

  remote-service:
    url: https://example.com/mcp
    headers:
      Authorization: "Bearer ${MCP_TOKEN}"
    authorization:
      policy: service_hints      # 明确选择接受服务的 readOnlyHint
      tools:
        search_issues: allow
        create_issue: ask
        delete_repository: deny  # 包括 bypassPermissions 在内都不能绕过
```

`env` 与 `headers` 的值支持 `${变量名}` 环境变量替换。MCP 服务连接后，其工具会注册给 Agent；可用 `/mcp` 检查连接状态。工具的注册名为 `mcp__<server>__<tool>`，但授权使用独立的 server/tool 身份，不依赖字符串拆分。

`enabled_tools` 和 `disabled_tools` 都使用 MCP 服务返回的原始工具名。省略 `enabled_tools` 表示允许服务动态发现的工具进入目录，空列表表示不注册任何工具；`disabled_tools` 默认为空，并在白名单之后排除工具，因此同名冲突时禁用优先。二者只是可选的暴露面收缩机制，MewCode 不会把服务返回的完整工具列表写回配置文件。

多层配置会分别合并连接和 `authorization`：高层只写 `authorization` 时会保留低层连接，工具覆盖按工具名合并，两个工具列表分别由高层整体替换；同一层重新声明 `command` 或 `url` 时，连接配置按服务器整体替换。最终每个 `servers` 条目必须获得有效连接。新格式必须包含 `version: 1`，顶层直接使用 `default_policy` 和 `servers`，不能再包一层 `mcp:`，也不能声明 `trusted`。

服务第一次连接前会弹出服务级确认。接受结果保存到 `~/.mewcode/mcp-state.yaml`，只绑定服务名和连接指纹；stdio 的解析后 command、args、env，或 HTTP 的 URL、headers 改变后都会重新询问。拒绝、无法交互或确认过程异常时都不会建立连接。静态 `mcp.yaml` 不提供跳过首次确认的 `trusted` 字段。

服务策略默认是 `cautious`：只有用户明确配置为 `allow` 或已经按精确工具定义批准的调用才自动执行。`balanced` 额外允许 MewCode 本地审核、版本锁定且定义未漂移的只读工具；`service_hints` 才会接受服务自己的 `readOnlyHint`。工具覆盖只支持 `allow`、`ask` 和硬拒绝 `deny`；工具副作用由系统内部评估，不要求用户分类。旧配置中的 `auto`、`prompt` 仍分别兼容为 `allow`、`ask`。

“始终允许”也保存到 `~/.mewcode/mcp-state.yaml`，绑定 server、tool、连接配置指纹和完整工具定义指纹；命令、参数、env、URL、headers、schema、描述或 annotations 改变后都会重新询问。状态文件不保存连接原值、调用参数或凭据。`dontAsk` 拒绝所有仍需询问的调用；`plan` 只允许本地 profile 精确认定的只读工具；`bypassPermissions` 仍不能绕过服务信任、工具暴露过滤或 `deny`。

为了兼容现有安装，若某一层没有新的 `mcp*.yaml`，同层 `config*.yaml` 中旧的 `mcp:` 块仍会读取；新文件存在时优先使用新文件，并忽略同层旧块。旧文件不会被自动删除或重写。新配置应只使用独立文件。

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

项目级定义优先于用户级和内置定义。主 Agent 通过 `Agent` 工具创建普通子 Agent 或团队成员；使用 `/tasks` 查看或取消后台任务，使用 `/trace` 查看父子关系和 Token 消耗。

`Agent` 工具把角色选择和上下文来源拆成两个独立字段：`subagent_type` 只选择角色及其提示词、模型和工具限制；`context_mode` 只决定子 Agent 是否继承当前对话。参数如下：

| 参数 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `prompt` | 是 | — | 子 Agent 的具体任务。`fresh` 时作为首个用户任务，`fork` 时追加到复制的父对话 |
| `description` | 是 | — | 简短任务摘要，应与详细 `prompt` 区分 |
| `subagent_type` | 否 | `general-purpose` | 子 Agent 角色；不能是空字符串 |
| `context_mode` | 否 | `fresh` | `fresh` 创建无父历史的新对话；`fork` 复制当前对话并追加任务 |
| `model` | 否 | `null` | 可选模型覆盖；省略时先使用角色配置，否则继承父 Agent 模型 |
| `run_in_background` | 否 | `false` | 显式请求后台执行；fork 和角色配置为后台的任务即使为 `false` 也会后台运行 |
| `name` | 否 | `null` | 后台任务显示名或团队成员基础名称 |
| `isolation` | 否 | `null` | 目前只支持 `worktree`；角色要求的 Worktree 隔离不能被调用参数降级 |
| `team_name` | 否 | `null` | 已存在的团队名称；填写后创建持久队友，省略时创建普通一次性子 Agent |

普通独立子 Agent 示例：

```json
{
  "prompt": "检查权限实现并返回风险列表",
  "description": "审查权限链",
  "subagent_type": "reviewer",
  "context_mode": "fresh"
}
```

需要继承当前对话的子 Agent 示例：

```json
{
  "prompt": "基于当前讨论继续检查遗漏的边界",
  "description": "继续上下文审查",
  "subagent_type": "reviewer",
  "context_mode": "fork"
}
```

`context_mode: fork` 只有在用户配置 `enable_fork: true` 时可用，并且必须存在活动父对话。fork、显式后台任务和角色配置为后台的任务会立即返回 Task ID；前台 `fresh` 任务直接内联返回结果。显式 `isolation: worktree` 的普通子 Agent 以及 tmux/iTerm2 pane 队友不支持 fork，并会在创建 Worktree 或 pane 前明确拒绝；进程内（`in-process`）队友支持角色与 fork 组合。Agent 参数 Schema 使用 `additionalProperties: false`，未知字段、旧式 `fork: true`、非法 `context_mode` 和非法 `isolation` 会被拒绝。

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

项目 Hook 的唯一配置来源是 `<项目>/.mewcode/hooks/hooks.yaml`；不存在该文件表示项目没有 Hook。文件必须使用 `version: 1` 和 `hooks` 列表的顶层结构，每个 Hook 都必须有非空且唯一的 `id`。未知顶层字段、未知 Hook/action 字段、错误版本、非映射或超过 256 KiB 的文件，以及逃逸项目根目录的符号链接都会被拒绝。

以下示例会在启动时执行一条命令：

```yaml
# <项目>/.mewcode/hooks/hooks.yaml
version: 1
hooks:
  - id: startup-check
    event: startup
    action:
      type: command
      command: git status --short
      timeout: 10
```

首次运行时，Hook 会沿用普通 `PermissionRequest` 事件逐条询问；`allow`/`allow_session` 只在当前会话生效，`allow_always` 原子写入 `~/.mewcode/hook-state.yaml`，并绑定规范化项目路径、Hook ID 和已校验 Hook 的语义指纹。`dontAsk` 只执行已有持久授权，`bypassPermissions` 临时激活所有 Hook 但不写入状态；非交互 `-p` 对未授权 Hook 直接拒绝，不等待输入。运行中的 Agent 不热加载同一工作区的 `hooks.yaml`，修改该文件后需要重启 Agent 才会应用；切换到另一个工作区时会重新加载其 Hook，加载失败则清空旧 Hook 并失败关闭。旧版 `config.yaml` 中出现顶层 `hooks` 会报迁移错误，不会兼容读取或重写；请将内容迁移到上述独立文件。

请审慎配置会执行命令或访问网络的 Hook，特别是 `pre_tool_use` 中可拒绝工具调用的规则。command Hook 展开上下文变量后仍复用灾难命令检测；command 和 HTTP Hook 缺少执行边界时会失败关闭。普通模式下，HTTP Hook 仅在 `sandbox.network_access: true` 时允许发出请求；`bypassPermissions` 的 full-access 策略会启用网络。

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
