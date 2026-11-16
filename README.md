# MewCode

编程任务评测的准备、预览及独立验收流程见 [SWE-bench 适配器说明](evals/coding/README.md)。

MewCode 是一个使用 Python 构建的终端 AI 编程助手。它可以在当前项目目录中与大语言模型协作完成代码阅读、修改、命令执行和多 Agent 任务，并提供权限控制、会话持久化、MCP、Skill 及 Git Worktree 等能力。

## 功能概览

- 追加式交互终端、内联 Slash 菜单、多行输入和可配置状态栏，以及 `-p` 非交互式命令行模式
- 支持 Anthropic、OpenAI 与 OpenAI 兼容 API
- 内置读写文件、搜索文件、文本检索和 Shell 命令等工具
- 分层权限控制与本地规则：可针对读、写、命令操作决定允许、询问或拒绝
- 会话持久化、上下文压缩、基于历史会话的长期记忆和文件修改检查点回退
- 交互式入口支持 MCP（Model Context Protocol）服务器连接与工具注册
- 项目级、用户级和内置 Skill；项目级、用户级和内置子 Agent
- 后台子 Agent、Agent 团队和执行追踪
- 启动时绑定的 Git Worktree 隔离会话，以及 Worktree 子 Agent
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

在用户目录创建 `~/.mewcode/providers.yaml`，专门保存模型服务配置。MewCode 只读取这一份文件，忽略项目的 `.mewcode/providers.yaml`，也不从 `config.yaml` 加载 `providers`。OpenAI 最小配置如下：

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-4.1
    api_key: 你的密钥  # 也可以省略，改用 OPENAI_API_KEY
```

Shell、执行次数和团队等运行设置放在 `~/.mewcode/config.yaml`，例如：

```yaml
shell_dialect: bash
max_iterations: 50  # 主 Agent 每个用户请求最多调用模型的次数
```

`config.yaml` 可以省略。每次启动默认 `default` 并尝试启用系统沙箱；旧 `permission_mode`、`sandbox.enabled` 和 `sandbox.required` 字段不再影响启动权限，`sandbox.network_access` 仍可配置。沙箱不可用时，交互启动会询问是否本次无沙箱继续，仍保留普通权限审批；非交互启动必须显式传入 `--allow-no-sandbox`，否则停止。提示只出现在选择时，状态栏不持续显示无沙箱标签。

在 Docker 等非特权容器中，Bubblewrap 通常无法挂载新的 `/proc`，自检会失败并停止。如果外层容器本身已经是你需要的隔离边界，可以在 `~/.mewcode/config.yaml` 中设置：

```yaml
sandbox:
  weaker_nested_proc: true
```

开启后，只有在新 `/proc` 挂载失败时才改为只读复用容器现有的 `/proc`，启动时会打印警告。文件写入范围和断网限制不变，其他进程的 `/proc/<pid>/root`、`environ` 等仍受内核跨命名空间检查保护；但沙箱内命令可以看到容器内的其他进程及其启动参数。该项只能在用户配置中开启，项目配置只能关闭它。

输入 `/permissions` 打开权限模式选择面板，提供 Default、Accept Edits、Plan、Auto、Full Access 和 Custom；打开时选中当前模式，`↑↓` 选择、`Enter` 确认、`Esc` 取消。移动光标不会修改权限，确认时仍检查父 Agent 权限上限、系统沙箱与规则变化；失败时保留原模式并显示原因。Auto 对应 `dontAsk`，自动执行但保留路径、敏感资源和沙箱检查；Full Access 对应 `bypassPermissions`，跳过权限规则与沙箱限制。

系统沙箱强制生效时，Default 和 Accept Edits 下的 Shell 命令默认直接在沙箱内执行，不再逐条确认：沙箱断网、只挂载运行时目录和工作区，`.mewcode/`、`.git/config`、`.git/hooks/` 只读且 `.git` 不能被替换。以下情况仍会拒绝或确认：灾难命令、能静态确定的工作区外路径、敏感文件与敏感环境变量、权限规则要求、独立后台进程，以及工作区内可能丢失未提交工作的操作（`rm -r/-f`、`find -delete`、`git reset --hard`、`git clean`、`git checkout -- <路径>`、`git restore`、`git push`、`git branch -D`、`git stash drop/clear`）和无法解析或运行时才确定要执行什么的命令。沙箱未强制生效（含原生 Windows）时仍只自动放行能证明只读的命令。

也可使用 `/permissions mode <模式>` 直接切换，旧 `/permission` 是兼容别名；`/plan`、`/p` 快速进入 Plan，`/do`、`/d` 恢复进入 Plan 前的模式。`--mode` 仅影响用户明确指定的本次启动。权限规则使用项目 `.mewcode/rules.yaml` 和 `rules.local.yaml`；新文件不存在时读取旧 `permissions.yaml`、`permissions.local.yaml`，首次保存本地规则会保留旧内容并写入新文件。普通模式禁止模型修改权限规则，Full Access 可以修改；返回受限模式前必须查看并确认规则变化，下次启动规则内容变化也需要重新确认。子 Agent 权限不能超过父 Agent。

Plan 模式下模型只能读取和查看，唯一能写的是本会话的计划文件 `.mewcode/plans/plan-<会话>.md`。规划没有固定步骤：模型先自己查代码，
只在遇到查不到的意图、偏好和取舍时，用 `AskUserQuestion` 出选择题（推荐项在第一个），你输入编号（多选用逗号分隔）或直接打字回答；
问清楚后写好计划并提交审批。审批时可以选：

- `[1]` acceptEdits 执行（推荐）：自动修改文件，命令在系统沙箱内运行，危险操作仍需确认；
- `[2]` 回到进入 Plan 前的模式执行；
- `[3]` bypassPermissions 执行：跳过权限规则与沙箱；
- `[4]` 继续规划：可以写修改意见，模型会留在 Plan 模式按意见修改；不写意见则结束本轮，等你继续说。

dontAsk 会拒绝不能证明为只读的命令（如运行测试），不适合执行计划，因此不再列出，仍可输入 `dontAsk` 选择。

`Grep` 和 `Glob` 在 git 仓库内按 git 的规则跳过被忽略的文件：读取各级 `.gitignore` 和 `.git/info/exclude`，
已跟踪的文件不算忽略；`.git`、`.venv`、`node_modules` 等目录，以及 `.mewcode/` 下 MewCode 自动生成的对话记录、文件备份和日志始终跳过。
要搜索被忽略的目录，把它作为 `path` 传入即可。`Glob` 和 `Grep` 的 `include` 支持 `**/*.{py,md}` 这样的花括号写法。

执行多步任务时，模型用 `TodoWrite` 维护待办清单（☐ 待做、◐ 进行中、☑ 完成），每次更新都会显示在终端里；计划批准后会先把计划拆成清单再动手。
清单只属于主会话，子 Agent 不能修改，Plan 模式下不可用。

已有配置需将完整的 `providers` 段移到用户的 `providers.yaml`，其余设置保留在原文件中；程序不会自动迁移或继续读取旧位置。MCP 配置只能放在 `mcp.yaml`（个人 `~/.mewcode/mcp.yaml`，项目 `.mewcode/mcp.yaml` 和 `.mewcode/mcp.local.yaml`），格式为顶层 `version`、`default_policy`、`servers`；`config.yaml` 中出现 `mcp` 段会报错，需要手动移到同目录的 `mcp.yaml`。

模型服务中的 `context_window` 以 tokens 为单位，省略或设为 `0` 时按以下顺序解析：服务端模型元数据、内置模型容量表、未知模型默认值 **256K tokens（262,144）**。手动填写正整数时优先使用该值，并跳过查询；已有模型容量表保持不变。

`anthropic` 查询模型的 `max_input_tokens`；`openai` 和 `openai-compat` 先查询模型详情，必要时查询模型列表并精确匹配模型 ID，读取 `context_window`、`context_length` 或 `max_input_tokens`。查询整体限时 3 秒、不自动重试，成功值只在当前服务配置对象中缓存。失败或缺少容量字段时继续启动并回退，不把输出 token 上限当成上下文容量。OpenAI 官方模型接口目前不返回容量字段，部分兼容服务会返回；这个自动查询机制不能保证所有服务都查到，也不会扩大服务端实际支持的窗口。

项目的 `.mewcode/config.yaml` 和 `.mewcode/config.local.yaml` 可以通过 `provider_models` 选择已配置服务的模型，但不能提供服务地址、协议或密钥：

```yaml
provider_models:
  - name: openai
    model: gpt-4.1-mini
```

项目设置仍需显式信任，且不能降低个人配置的沙箱限制或提高执行次数上限。项目的 `mcp.yaml`、`mcp.local.yaml` 可以放宽 MCP 工具授权，因此与权限规则文件一样，内容变化后下次启动需要重新信任；`config.yaml` 中其他设置的修改不会撤销信任。从主目录启动时，个人 `config.yaml` 和 `mcp.yaml` 只作为用户配置加载一次。

密钥推荐通过环境变量提供，避免在文件中保存明文密钥：

```bash
export OPENAI_API_KEY="你的密钥"
```

Windows PowerShell 使用 `$env:OPENAI_API_KEY = "你的密钥"`。Anthropic 使用
`ANTHROPIC_API_KEY`；OpenAI 兼容服务需将 `protocol` 设为 `openai-compat`，
并填写对应的 `base_url` 和 `model`。

MewCode 在完整模型响应到达后检查本批工具调用的编号。编号重复、缺失或为空时，
本批工具不执行，异常响应不进入会话历史；调用预算允许时自动重试一次，无需用户确认。
重试计入 `max_iterations`，再次异常或达到上限时明确报错，先前已完成的工具不会重跑。
每次调用另有 MewCode 生成的内部唯一编号，用于隔离执行记录；返回模型的结果仍使用
服务端提供的调用编号。正常流式参数分段不会被当成重复调用。

可以配置多个 Provider。子 Agent 通过 Agent 工具的 `provider` 参数选择已配置的
Provider；省略该参数时继承父 Agent。`model` 省略时使用所选 Provider 的默认模型，
显式填写时只覆盖该 Provider 的模型：

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: gpt-5
  - name: anthropic
    protocol: anthropic
    base_url: https://api.anthropic.com
    model: claude-sonnet-4-6
```

例如子 Agent 可以请求 `provider: anthropic`、`model: claude-opus-4-6`。

### 2. 启动

交互式启动：

```bash
uv run mewcode
```

交互界面会把历史输出保留在普通终端滚动区，只更新底部的输入框、Slash 菜单和状态栏。输入 `/` 可打开命令菜单；使用方向键选择，按 `Tab` 补全。`Enter` 提交当前输入，支持 Kitty 键盘协议的终端可用 `Shift+Enter` 插入换行，`Ctrl+J` 是兼容性更好的换行方式。Windows Terminal 1.24 需要为 `Shift+Enter` 配置 `sendInput` 映射，也可以升级到 1.25 或更高版本。

请求运行时，输入框上方显示动态 `Working`、当前步骤、等待秒数与 `Esc` 取消入口；等待审批或用户回答时暂停显示和计时。工具成功后只保留一行执行记录，默认隐藏参数字典和原始输出，失败时显示简短错误原因。取消回合只显示一条提示，各工具的取消状态仍保存在详情中。

审批使用独立选择面板，显示工作目录、操作说明与完整参数：`↑↓` 选择、`Enter` 确认、`Esc` 拒绝，也可直接按数字或 `y/s/a/n`；仅显示此次请求允许的授权选项。长内容可用 `PgUp/PgDn` 翻页。聊天草稿和已排队消息不会成为审批答案，审批结束后恢复草稿。

输入 `/tools` 列出最近 10 条记录，`/tools <序号>` 查看该条记录的参数与工具返回的输出，`/tools last` 查看最后一条。详情查看不会调用模型或重新执行工具；清除或切换会话时更新工具记录，恢复会话后可查看恢复历史中的工具调用。默认状态栏显示模型、目录、上下文使用量和权限模式；`/statusline` 可选择额外的运行状态和沙箱策略，已有自定义配置继续生效。模式名称与 `/permissions` 面板一致，旧 `approval-mode` 字段也显示所选模式；多个字段指向同一模式时只显示一次。

非交互式执行单条任务：

```bash
uv run mewcode -p "检查当前项目的测试失败原因并给出修复建议"
```

`-p` 非交互入口当前不初始化 `MCPManager`，因此不会注册 MCP 工具。

加上 `--events-jsonl <文件>` 可以把本次运行的过程写成 JSON Lines（每行一个 JSON 对象），便于统计花费和缓存命中率：

```bash
uv run mewcode --events-jsonl run.jsonl -p "运行测试并修复失败的用例"
```

每次调用模型写一条 `model_call`，包含未命中缓存的输入、命中缓存的输入（`cache_read_tokens`）、输出 Token 和本次命中率。工具调用、工具结果、无人值守时的审批结果分别写成 `tool_call`、`tool_result`、`permission_request`，最后写一条 `run_end` 汇总总用量和整体命中率。文件以 0600 权限新建，路径已存在时拒绝覆盖。相对路径按启动目录解析，不受 `-C` 影响。文件里会有工具参数和输出（长字符串截断到 2000 字符），不要提交到仓库。子 Agent 的模型调用目前不计入。

也可以选择工作目录，或在仓库外创建一个托管 Git Worktree 后启动独立会话：

```bash
uv run mewcode -C /path/to/repo
uv run mewcode -C /path/to/repo --worktree
uv run mewcode -C /path/to/repo --worktree --worktree-base main
```

托管 Worktree 默认位于 `~/.mewcode/worktrees/<repo-id>/`，使用 detached HEAD。
会话从启动开始绑定该目录；模型不能在运行中切换当前会话的工作区。创建 Worktree
只检出所选基线提交中的 Git 跟踪内容，不复制 `.env`、其他 ignored 文件或依赖目录，
也不创建跨工作区软链接。依赖需要在每个 Worktree 中独立安装；MewCode 会继续从原仓库
读取已信任的本机配置与权限控制文件，但运行时文件、会话和沙箱都绑定新 Worktree。

也可在启动时覆盖配置文件中的权限模式：

```bash
uv run mewcode --mode acceptEdits
```

`--mode bypassPermissions` 表示 full access：工具直接在宿主环境运行，启动时不要求
系统沙箱可用。切回受限模式时会重新检查沙箱；若配置要求强制沙箱而后端不可用，
模式切换会失败并保留原模式。full access 不提供工具与控制进程凭据之间的系统级隔离。

Shell 前台输出的内存预览合计最多保留 1 MiB，完整标准输出和错误输出分别写入
会话临时日志，工具结果会给出日志路径。受管理后台任务也保留日志，可在会话中按需读取。
日志默认每次执行最多 64 MiB、每会话最多 256 MiB，并限制为 1024 组；超限、写入失败、
超时或取消时会标明日志不完整。日志随会话临时目录清理，需要长期保留时应提前导出。

### 3. 会话保留

会话记录保存在工作目录的 `.mewcode/sessions/`，可用 `/session resume` 恢复。默认永久保留，
不会自动删除；不需要的会话用 `/session delete` 手动删除。需要按时间清理时，在个人
`~/.mewcode/config.yaml` 中设置保留天数，启动时会删除超过该天数未活动的会话（正在被其他进程
使用的会话不会删除）：

```yaml
session:
  retention_days: 90
```

该设置只能写在个人配置中，项目配置出现 `session` 段会报错，防止仓库配置删除你的会话历史。

### 4. 长期记忆

会话进行时不提取记忆。每次交互式启动后，MewCode 在后台处理本项目中已正常退出、或闲置超过
`idle_minutes`（默认 60 分钟）且没有被其他进程使用的旧会话：

1. 提取：按会话从新到旧、一次一个请求，把上次处理位置之后新增的对话发给当前模型，找出值得
   长期保存的内容。每条候选必须逐字引用对话原文；跨项目的用户记忆只能引用你本人说的话，
   不能来自文件或工具输出。常见格式的密钥会被替换为 `[REDACTED]`。用 `/rewind` 撤销的对话不会被提取。
   同一请求还会生成这段对话的摘要（做了什么、决定和原因、关键命令、问题和结果），存为该会话的摘要文件。
2. 维护：不调用模型。统计每条记忆被用到的次数（见下文“使用统计”），删除长期没用到的条目和会话摘要。
3. 整理：把候选合并进 `MEMORY.md`（带编号的详细条目）和 `memory_summary.md`（摘要），去重、删除过时内容，
   摘要优先放常用的条目。结果超过长度上限时重试一次，仍超限则保留旧版本；每次整理前备份，保留最近 5 份。

首次启用只处理最近 30 天内的会话。模型请求出错（例如限流）时本次后台任务停止，已完成的进度保留，
下次启动继续。记忆保存在个人目录中，不写入仓库：

```text
~/.mewcode/memory/                          用户级：偏好、纠正（跨项目）
~/.mewcode/projects/<项目标识>/memory/       项目级：项目知识、参考资料、会话摘要 sessions/（同一仓库的 worktree 共用）
```

会话开始时注入两份 `memory_summary.md`（用户级最多 4,000 字，项目级最多 8,000 字）和一段固定的查询说明
（什么时候查、怎么查、每个任务最多查 3 次、冲突时“你当前的要求 > 代码现状 > 项目记忆 > 用户记忆”），
会话中途不再重新读取，新整理的内容从下个会话开始生效。模型需要细节时用只读的 `MemoryRead` 工具按关键词搜索
`MEMORY.md` 和会话摘要，或读取某次会话的摘要全文；你明确要求“记住”或“忘掉”某件事时，模型用 `MemoryNote` 记一条笔记，默认模式和
acceptEdits 模式下需要你确认，Plan 模式下不可用。

使用统计与自动淘汰：`MEMORY.md` 的每条记忆有编号（用户级 `u1`、项目级 `p1`……），由程序分配，整理时保持不变。
模型回答用到某条记忆时，会在回答末尾附一行 `<memory-used>p12</memory-used>`；这一行不显示，但保留在会话记录中，
连同 `MemoryRead` 的搜索命中，在会话处理时计入使用次数。某条记忆或会话摘要在所属范围最近
`max_unused_active_days`（默认 30）个“有会话的日子”里既没被用到、也没被重新确认，就会被删除；按有会话的日子
计算，所以很久不打开某个项目不会清空它的记忆。`/memory` 会列出最近因此删除的条目，删除前的版本在备份中。

在对话里说“忘掉 X”“把 X 那条删掉”，之后的整理会把相关条目从记忆中删除，不留说明，并删掉会话摘要中提到它的行；
删除要求同样只认你本人说的话。删除只针对当前生效的记忆：旧内容仍留在最近 5 份备份（`history/`）和原始会话记录中，
需要彻底清除时可用 `/memory clear --yes`，或手动删除对应备份。

`/memory` 查看两份摘要和待整理数量，`/memory path` 显示目录，`/memory clear --yes` 清空全部记忆。
旧版本的 `~/.mewcode/memories.md` 会在首次运行时并入整理并改名为 `memories.md.migrated`；项目目录中的
旧 `.mewcode/memories.md` 也会被并入，但文件保持不动，可自行删除。`-p` 非交互模式不读取也不写入记忆。
关闭或调整等待时间（只能写在个人配置中）：

```yaml
memory:
  enabled: true
  idle_minutes: 60
  max_unused_active_days: 30   # null 表示不自动淘汰
```

## 命令 Hook 的输入

项目 Hook 配置位于 `.mewcode/hooks/hooks.yaml`。命令 Hook 执行固定的
`action.command`，上下文通过标准输入中的一行 UTF-8 JSON 传入，字段为
`event_name`、`tool_name`、`tool_args`、`file_path`、`message` 和 `error`。

例如，配置一个读取文件前显示路径的 Hook：

```yaml
version: 1
hooks:
  - id: report-file
    event: pre_tool_use
    if: 'tool == "ReadFile"'
    action:
      type: command
      command: python -I .mewcode/hooks/report_file.py
```

对应的 `.mewcode/hooks/report_file.py`：

```python
import json
import sys

context = json.load(sys.stdin)
print(context["file_path"])
```

旧式命令模板中的 `$EVENT`、`$TOOL_NAME`、`$FILE_PATH`、`$MESSAGE`、
`$ERROR` 和 `$TOOL_ARGS.*` 已停止支持；加载配置或执行命令时会报错并提示
改为从 stdin 读取 JSON。迁移时将模板改为固定脚本命令，由脚本读取所需字段；
调用其他程序时使用独立参数列表，不把输入重新拼成 Shell 命令。
修改 Hook 配置后需要重新授权。prompt 和 HTTP Hook 的文本展开方式保持原有行为。

标准输入写入、输出读取同时进行，并受命令 Hook 的超时和取消控制。
Hook 不读取输入而正常退出时仍保留其退出码和输出；无效上下文无法编码为 JSON
时会在启动进程前报错，前置 Hook 失败会拒绝本次工具调用。

## HTTP Hook 的请求传递

HTTP Hook 的 URL、请求体和请求头通过专用 worker 的标准输入传入，不再生成
`session_tmp/http-hook-*.json` 请求文件，也不把请求内容放进进程启动参数或环境变量。
并发工具即使能读写会话临时目录，也无法通过该目录读取授权头或修改待发送请求。
HTTP Hook 配置格式保持原有方式，仍需要执行授权和网络访问权限。

worker 沿用现有沙箱执行器的超时、取消和进程树清理，不跟随重定向，响应大小仍受限制。
请求输入不落盘；服务响应仍作为 Hook 输出处理，因此响应本身可能包含的敏感内容
需要由配置者和服务端控制。管道输入不等于原生 Windows 已具备 OS 沙箱。

## Shell 任务与独立服务

`Bash.execution_mode` 保留三种模式：

| 模式 | Esc / 取消当前回合 | 退出 MewCode | 管理记录 |
| --- | --- | --- | --- |
| `foreground` | 停止任务及受管后代 | 清理 | 前台结果和会话日志 |
| `managed_background` | 继续运行 | 停止任务及受管后代 | 当前会话中的任务编号 |
| `detached_background` | 启动交接完成后继续运行 | 保留服务 | 持久服务编号、状态和日志 |

父进程退出、输出管道关闭和整个受管范围结束分别判断；后代关闭输出后继续运行，
或在 Linux 上多次派生并新建进程会话，也继续受到生命周期管理。
清理无法确认时会保留管理记录、相关句柄和会话目录，显示未确认，供后续重试。
输出排空有单独的期限，排空失败不会被描述成程序运行超时。

可在重新启动 MewCode 后管理独立服务：

```text
/processes
/processes info <任务编号或服务编号>
/processes output <编号> stdout
/processes output <编号> stderr
/processes stop <编号>
```

Agent 使用 `ProcessList`、`ProcessOutput`、`ProcessStop`，仍经过统一权限检查和 Hook。
Agent 查询和停止范围限制在当前授权工作区；Plan 模式不能通过 `ProcessStop` 停止进程。
这些工具也向允许执行 Bash 的异步子 Agent 和队友提供，不与团队任务板的 `TaskList`、`TaskStop` 混用。

独立服务控制记录和日志存放在 `~/.mewcode/services/<service-id>/`，本次服务的可写临时
运行目录为 `~/.mewcode/service-runs/<service-id>/`。控制记录与可写运行目录分开，
普通受限工具无法直接读写这些控制文件或其他服务的运行目录。
启动环境通过输入管道传给管理进程，不写入服务状态文件。
服务停止后仍保留日志和运行目录；单个服务的 stdout/stderr 日志合计最多保留 64 MiB，
超过上限会继续排空输出并明确标记日志不完整。

工作目录仍是启动时的项目目录，不会自动复制项目。长期服务应使用不会自动删除的项目目录；
独立服务不能从会话临时目录作为工作目录启动。
服务身份核验目前支持 Linux/WSL 和 Windows；其他平台会拒绝启动独立服务。
Windows 的 Job Object 用于管理进程，不代表已提供文件或网络的 OS 沙箱。

本轮未增加自动转后台。`timeout` 仍是前台任务的运行期限，到期停止程序，
不会把超时自动解释成转后台；托管后台和独立服务没有新增运行期限。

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
