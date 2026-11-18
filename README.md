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
max_iterations: null  # 每个用户请求最多调用模型的次数；默认 null，不限制
```

`config.yaml` 可以省略。每次启动默认 `default` 并尝试启用系统沙箱；旧 `permission_mode`、`sandbox.enabled` 和 `sandbox.required` 字段不再影响启动权限，`sandbox.network_access` 仍可配置。沙箱不可用时，交互启动会询问是否本次无沙箱继续，仍保留普通权限审批；非交互启动必须显式传入 `--allow-no-sandbox`，否则停止。提示只出现在选择时，状态栏不持续显示无沙箱标签。

在 Docker 等非特权容器中，Bubblewrap 通常无法挂载新的 `/proc`，自检会失败并停止。如果外层容器本身已经是你需要的隔离边界，可以在 `~/.mewcode/config.yaml` 中设置：

```yaml
sandbox:
  weaker_nested_proc: true
```

开启后，只有在新 `/proc` 挂载失败时才改为只读复用容器现有的 `/proc`，启动时会打印警告。文件写入范围和断网限制不变，其他进程的 `/proc/<pid>/root`、`environ` 等仍受内核跨命名空间检查保护；但沙箱内命令可以看到容器内的其他进程及其启动参数。该项只能在用户配置中开启，项目配置只能关闭它。

沙箱内的 Python 进程（文件读写进程、Hook、用 Python 启动的 MCP 服务器等）使用运行 MewCode 的那个 Python。uv、pyenv、conda 等把 Python 装在 `/usr` 以外时也能使用：MewCode 只读挂载虚拟环境和它背后的真实安装目录（`sys.base_prefix`），并在沙箱内原样重建从 `sys.executable` 到真实解释器之间的软链接。安装目录是主目录本身、主目录的上级目录、`~/.local` 或 `~/.config` 时不会挂载，以免把整个主目录暴露给沙箱，此时沙箱内的 Python 无法启动，日志中会有警告；请改用装在独立目录中的 Python（例如 uv 默认的 `~/.local/share/uv/python/...`）。conda 的安装目录会整体只读可见，包括其中的其他环境。

输入 `/permissions` 打开权限模式选择面板，提供 Default、Accept Edits、Plan、Auto、Full Access 和 Custom；打开时选中当前模式，`↑↓` 选择、`Enter` 确认、`Esc` 取消。移动光标不会修改权限，确认时仍检查父 Agent 权限上限、系统沙箱与规则变化；失败时保留原模式并显示原因。Auto 对应 `dontAsk`，自动执行但保留路径、敏感资源和沙箱检查；Full Access 对应 `bypassPermissions`，跳过权限规则与沙箱限制。

系统沙箱强制生效时，Default 和 Accept Edits 下的 Shell 命令默认直接在沙箱内执行，不再逐条确认：沙箱断网、只挂载运行时目录和工作区，`.mewcode/`、`.git/config`、`.git/hooks/` 只读且 `.git` 不能被替换。以下情况仍会拒绝或确认：灾难命令、能静态确定的工作区外路径、敏感文件与敏感环境变量、权限规则要求、独立后台进程，以及工作区内可能丢失未提交工作的操作（`rm -r/-f`、`find -delete`、`git reset --hard`、`git clean`、`git checkout -- <路径>`、`git restore`、`git push`、`git branch -D`、`git stash drop/clear`）和无法解析或运行时才确定要执行什么的命令。沙箱未强制生效（含原生 Windows）时仍只自动放行能证明只读的命令。

也可使用 `/permissions mode <模式>` 直接切换，旧 `/permission` 是兼容别名；`/plan`、`/p` 快速进入 Plan，`/do`、`/d` 恢复进入 Plan 前的模式。`--mode` 仅影响用户明确指定的本次启动。权限规则使用项目 `.mewcode/rules.yaml` 和 `rules.local.yaml`；新文件不存在时读取旧 `permissions.yaml`、`permissions.local.yaml`，首次保存本地规则会保留旧内容并写入新文件。普通模式禁止模型修改权限规则，Full Access 可以修改；返回受限模式前必须查看并确认规则变化，下次启动规则内容变化也需要重新确认。子 Agent 权限不能超过父 Agent。

审批只覆盖你看到的那次操作：

- 选"保存允许规则"后，Shell 命令保存为**精确规则**（`auto.rules` 里的 `exact = True`），只放行完全相同的命令；追加参数（如 `--force`）、换路径都会重新询问。文件路径中的 `*`、`?`、`[` 按字面保存，不会变成通配符。手写在 `.mewcode/rules/*.rules` 里的 `prefix_rule` 仍按前缀匹配，也可以写 `exact = True`。
- 允许规则不能放行工作区内的破坏性操作（上面列出的 `rm -r/-f`、`git push`、`git reset --hard` 等），沙箱未强制生效时也不能放行参数里指向工作区外的路径；这类操作每次都要确认，也不提供"保存允许规则"。
- 审批框里选「拒绝，并告诉 MewCode 该怎么做」（`t`）后可以输入一行说明，模型会收到你的原话并按它调整做法，而不是换个写法重试；直接回车则只拒绝。
- 审批请求超过有效期（默认 30 分钟）后再批准不会执行，模型需要重新发起；审批框会显示请求已等待多久。`git push` 的审批还绑定发起时的分支和 HEAD，批准前本地又有新提交时不会推送。
- 有副作用的调用结果未确认（命令超时、取消后无法确认进程是否退出、崩溃时只记录了开始）后，模型再次发起同一个操作必须经你确认，不能保存为规则；同一命令换个参数顺序也算同一个操作。记录保存在会话目录里，重启后仍然有效；你批准且这次执行有了明确结果后解除。
- 每个有副作用的调用都带一个幂等键（同一个操作只用一个键）。重做结果未确认的操作时沿用上次的键，而不是生成新键：团队工具 TaskCreate、SendMessage 按这个键去重，确认重做后不会多建任务、不会重复投递，分配任务的通知也只发一次。MCP 调用把键放在请求的 `_meta["mewcode/idempotency-key"]` 里；MCP 没有标准的幂等字段，只有识别这个键的服务器才会去重，其他服务器和 Shell 命令重做时仍可能重复执行，所以仍然需要你确认。
- 恢复会话时，对中断前只记录了"开始"、没有结果的调用，MewCode 会先向接收方查询实际结果，查不到才按"结果未知"处理：TaskCreate 按键查任务板（团队重建后任务板已更换，不再据此下结论），SendMessage 逐个查收件人的信箱（消息被读走后信箱仍保留送达记录），以远程任务方式运行的 MCP 调用按记录下来的任务 ID 向服务器查询。查询本身不会重新执行操作；部分送达的消息仍算结果未确认，原样重发时只补发没收到的收件人。
- MCP 服务器声明支持以远程任务方式调用工具（`tasks.requests.tools.call`）时，只有在工具列表里声明 `execution.taskSupport` 为 `optional` 或 `required` 的工具才按任务方式调用，没有声明或声明为 `forbidden` 的工具按普通请求调用。服务器还声明了 `tasks.cancel` 时才注册取消远程任务的工具，回合被中断时也才向服务器请求取消；否则只提示该任务可能仍在运行。

```yaml
approval_ttl_seconds: 1800   # 审批请求的有效期；项目配置只能调短
```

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

读代码按"先找文件、再看内容"逐步展开，每一步返回的量都有上限：

- `Grep` 默认只列出匹配的文件；`output_mode: content` 返回 `文件:行号:内容`，可用 `context`（最多 10）带上前后几行，上下文行用 `文件-行号-内容` 表示，不相连的片段之间用 `--` 分隔；`output_mode: count` 返回每个文件的匹配行数和总数。结果最多 `head_limit` 条（默认 100，最多 1000），总长度最多 4 万字符，超出时末尾注明还有多少条未显示，提示缩小范围；超过 500 字符的行会截断并注明。
- `Glob` 按路径排序返回匹配的文件，最多 `head_limit` 条（默认 100，最多 1000），总长度最多 4 万字符，超出时同样注明还有多少条。
- `ReadFile` 一次最多返回 4 万字符，单行超过 2000 字符时截断并注明。没读到文件末尾或从中间开始读时，结尾会写明"第几行到第几行、共多少行"以及继续读要用的 `offset`。这几个工具的 4 万字符上限都低于下面的落盘阈值，所以它们的结果总能直接交给模型，落盘的大结果也能用 `ReadFile` 分段读回。

执行多步任务时，模型用 `TodoWrite` 维护待办清单（☐ 待做、◐ 进行中、☑ 完成），每次更新都会显示在终端里；计划批准后会先把计划拆成清单再动手。
清单只属于主会话，子 Agent 不能修改，Plan 模式下不可用。

已有配置需将完整的 `providers` 段移到用户的 `providers.yaml`，其余设置保留在原文件中；程序不会自动迁移或继续读取旧位置。MCP 配置只能放在 `mcp.yaml`（个人 `~/.mewcode/mcp.yaml`，项目 `.mewcode/mcp.yaml` 和 `.mewcode/mcp.local.yaml`），格式为顶层 `version`、`default_policy`、`servers`；`config.yaml` 中出现 `mcp` 段会报错，需要手动移到同目录的 `mcp.yaml`。

模型服务中的 `context_window` 以 tokens 为单位，省略或设为 `0` 时按以下顺序解析：服务端模型元数据、内置模型容量表、未知模型默认值 **256K tokens（262,144）**。手动填写正整数时优先使用该值，并跳过查询；已有模型容量表保持不变。

`anthropic` 查询模型的 `max_input_tokens`；`openai` 和 `openai-compat` 先查询模型详情，必要时查询模型列表并精确匹配模型 ID，读取 `context_window`、`context_length` 或 `max_input_tokens`。查询整体限时 3 秒、不自动重试，成功值只在当前服务配置对象中缓存。失败或缺少容量字段时继续启动并回退，不把输出 token 上限当成上下文容量。OpenAI 官方模型接口目前不返回容量字段，部分兼容服务会返回；这个自动查询机制不能保证所有服务都查到，也不会扩大服务端实际支持的窗口。

上下文压缩分两层。每次调用模型前，单条超过 5 万字符或同批合计超过 20 万字符的工具结果会落盘到 `.mewcode/session/tool-results/`，对话里只留开头和结尾的预览及文件路径。已经发给模型的旧结果不会再被裁剪或改写，以免让其后的提示词缓存失效。上下文用量达到「窗口 − 3.3 万 tokens」时自动做摘要压缩（也可用 `/compact [保留重点]` 手动压缩），近期消息原样保留，用户原话由程序直接摘录附在摘要后，被摘要的原文写入会话目录下的 `compacted/`，并附回压缩前的待办清单和最近读过的文件。待办清单和已读文件快照保存在会话目录中，恢复会话后仍可用于下一次压缩。如果估算没有触发压缩，而模型服务报告请求超出了上下文窗口，MewCode 会立即压缩一次并重试这次调用；重试仍超限才报错。限流（429）不算超限。

模型服务可设置 `auto_compact_ratio`（0.3～0.95），让自动压缩在用量达到窗口的这个比例时提前触发。它只能让压缩更早发生：如果按比例算出的值高于「窗口 − 3.3 万 tokens」，仍以后者为准，因为生成摘要本身也需要预留空间。

模型服务还可设置 `stream_idle_timeout`（秒，默认 600，`0` 表示不限制）：流式响应连续这么久没有收到任何数据时中止这次调用，并提示可以重试或调大该值。它不是总时长，只要服务端还在发送内容（包括思考过程），再长的回答也不会被中止；连接建立仍限时 10 秒。请求还没开始返回内容就超时时，模型 SDK 会自动重试，默认 2 次。流已经开始后中途断开（连接被关闭、超过空闲超时，或 Anthropic 在流中返回 `overloaded_error`/`api_error`）时，MewCode 会自动重试这次模型调用 1 次，终端显示一行 `retry:`；断开前已显示的半截内容会留在屏幕上，重试的回答从下一行开始。重试同样受 `--max-time` 时长预算约束。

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
重试计入 `max_iterations`，再次异常时明确报错，先前已完成的工具不会重跑。
每次调用另有 MewCode 生成的内部唯一编号，用于隔离执行记录；返回模型的结果仍使用
服务端提供的调用编号。正常流式参数分段不会被当成重复调用。

### 循环防护与预算

同一个请求里，MewCode 会检查 Agent 是不是在空转。发现问题时，它在对话末尾追加一条提醒，让模型换个做法，并不拦截工具调用；提醒追加在末尾，不影响提示词缓存。检查规则如下：

- **重复调用**：工具名、参数和结果都相同的调用连续出现 3、5、8 次。结果算在指纹里，所以"读、改、读"或者轮询时结果在变，都不算重复。
- **同样的失败**：同一个工具换了参数，仍然连续 3、5 次返回同样的报错。
- **调用循环**：由 2 到 3 步组成的片段，比如"读 A、读 B"，原样重复 3 轮。
- **工具调用较多**：一个请求的工具调用累计达到 50 次时提醒一次。

每个请求最多提醒 3 次，用户发出新请求后重新计数。`TodoWrite`、`TaskList`、`TaskGet` 这类记账工具不参与计数。

另外，TODO 列表还有没完成的项、但已经连续 10 次模型调用没有更新时，MewCode 会把未完成的项重新列给模型，提醒它更新列表或继续做当前项；之后每隔 10 次调用最多再提醒一次。Plan 模式下不提醒（这时 `TodoWrite` 会被拒绝）。

调用次数默认不限制，长任务不会因为次数多被停下。设置了 `max_iterations` 时，达到上限后 MewCode 会再给模型一次不带工具执行的收尾调用，请它说明已完成的工作、卡在哪里和下一步，然后输出一份由程序统计的报告：调用次数、用时、token、改过的文件和最近的报错。超出时间或 token 预算时，不再调用模型，直接输出这份报告，并把报告写进对话；之后说"继续"，会在已有结果上接着做。

```yaml
# ~/.mewcode/config.yaml
loop_guard:
  enabled: true
  repeat_thresholds: [3, 5, 8]
  failure_thresholds: [3, 5]
  cycle_repeats: 3          # 0 表示关闭
  tool_call_warning: 50     # 0 表示关闭
  max_reminders: 3
  stop_after_reminders: false  # true：提醒用完后仍在空转，就结束请求并收尾
  todo_reminder_interval: 10   # TODO 列表多少次模型调用未更新就提醒；0 表示关闭
  exclude_tools: [TodoWrite, TaskList, TaskGet]
budget:
  max_request_seconds: null   # 单个请求的时长上限，不含等待你审批的时间
  max_request_tokens: null    # 单个请求的 token 上限，缓存读取按 1/10 计
```

`-p` 和交互模式都可以用 `--max-time <秒>`、`--max-tokens <数量>` 临时覆盖预算。预算默认不限制。token 预算在下一次调用模型之前检查；时长预算也在调用模型前检查，并且会中止到时仍未结束的模型调用（例如服务端停止响应），但不会打断正在执行的工具。`loop_guard` 只能写在用户配置里；项目配置可以调低 `budget` 和 `max_iterations`，不能调高，也不能取消用户设置的上限。子 Agent 和团队队友使用同样的设置，但单独计数；角色定义里写了 `maxTurns` 时，按 `maxTurns` 限制调用次数。

### 完成检查（基于证据的完成判断）

模型说"已修复、测试通过"不代表真的做了。每轮结束时，MewCode 根据自己执行过的工具调用（而不是模型的回答）生成一段证据，附在回答后面：

```text
── 本轮证据（由 MewCode 根据工具执行记录生成）──
改动：src/auth.py、tests/test_auth.py
检查（最后一次改动之后）：`pytest tests/test_auth.py` → 退出码 0
结论：改动后的检查通过（只说明这些检查通过，不代表全部功能正确）
```

- 改动：WriteFile/EditFile 写过的文件；在 Git 仓库里，Shell 命令和子 Agent 改动的文件由 Git 快照补上（只改 `.md` 等文档不算需要检查的改动）。
- 检查：最后一次改动之后运行的测试、lint、类型检查和构建命令及其退出码。只有真正运行检查工具的命令才算（命令本身或 `uv run`、`timeout`、`env` 等包装之后的命令是 `pytest`、`ruff`、`npm test` 等），`cat pytest.ini`、`pip install pytest` 这种只是提到检查工具的不算。超时或被中断的检查记为"结果未确认"。仓库自带的测试入口也算检查：`python tests/runtests.py`（Django）、`bin/test`（SymPy）、`python manage.py test`、`python -m django test`。MewCode 自己写在 `.mewcode/` 下的会话、检查点和日志文件不算工作区改动。
- 退出码只在能证明检查本身结果时才采信：`pytest | tail -20`（管道的退出码来自 `tail`）、`pytest || true`、`pytest; echo done`、后台运行或写在 `if` 里的检查，退出码可能来自别的命令，也记为"结果未确认"，并提示去掉管道或在命令开头加 `set -o pipefail;`。`cd pkg && pytest`、`pytest > log.txt`、`pytest && echo OK` 照常按检查本身的退出码判断。
- 结论只有五种：无代码改动（不显示）、改动后的检查通过、改动后没有运行检查、改动后的检查没有通过、有检查或操作的结果未确认；失败、被拒绝或结果未知的工具调用也会列出。
- 交互模式显示在回答下方；`-p` 模式写到 stderr，stdout 仍然只有回答；执行追踪里记为 `turn_evidence`。

```yaml
completion_check: annotate   # off | annotate（默认，只附证据）| require
```

`require` 时，如果结论是"没有运行检查""检查没有通过"或"结果未确认"，MewCode 会在结束前把证据交给模型，要求它运行检查或明确说明哪些没有验证，每轮最多一次。项目配置只能把它调严（`off` < `annotate` < `require`），不能调松。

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

`-p` 把回答打印到 stdout，证据、警告等诊断打印到 stderr。加上 `--output json` 后，stdout 只有一个 JSON 对象，便于脚本读取：

```json
{"status": "completed", "stop_reason": null, "stop_report": null, "error": null,
 "result": "最后的回答",
 "evidence": {"status": "verified", "changed_files": ["app.py"], "other_changed_files": [],
              "checks": [{"command": "pytest -q", "outcome": "ok", "exit_code": 0}], "problems": []},
 "usage": {"input_tokens": 1200, "output_tokens": 300}, "session_id": "session_..."}
```

`status` 为 `completed`、`stopped`（被时长、token、模型调用上限、循环防护停下，等待队友超过 `team_wait_timeout`，或 `--goal` 的目标没有完成）或 `error`。退出码和它对应：

| 退出码 | 含义 |
| --- | --- |
| 0 | 正常完成 |
| 1 | 运行出错（模型服务报错等） |
| 2 | 命令行用法错误 |
| 3 | 被上限、循环防护或未完成的目标停下；`mewcode tool` 中表示调用被拒绝、没有执行 |

退出码为 0 只说明 MewCode 认为任务结束了。任务是否真的完成，还要看 `evidence`（改了哪些文件、改动后运行了哪些检查）和实际产物。被停下时 stdout 打印停止报告，不再打印 Python 调用栈。

`mewcode tool` 不经过模型，单独执行一次工具，用来复现和排查某次工具调用：

```bash
mewcode tool --list                                   # 可用工具（JSON）
mewcode tool Grep --schema                            # 参数格式
mewcode tool Grep --args-json '{"pattern": "def login", "output_mode": "content"}'
echo '{"file_path": "app.py"}' | mewcode tool ReadFile --args-json -
```

调用和模型发起的调用走完全相同的权限检查、Hook、审批和沙箱，没有另开执行路径，`--mode`、`-C` 等全局参数照常生效（写在 `tool` 之前）。需要审批的调用会被自动拒绝，退出码 3；要执行就换成合适的 `--mode`。结果是一个 JSON 对象：`status`（`ok`、`error`、`denied`）、`output`、`exit_code`、`permission`（权限决定和原因）等。工具名或参数不对时退出码为 2，并给出可用工具或参数校验错误。它不调用模型，没有配置 `~/.mewcode/providers.yaml` 也能用。只读工具的运行不留下会话记录；可能改动文件的工具会保留会话，以便用文件历史撤销改动。

`-p` 运行、后台子 Agent 和 fork 模式的技能没有人可以审批：需要审批的调用会被自动拒绝（`dontAsk` 模式自动允许）。模型收到的说明是“这次运行没有人能审批，调用没有执行，不要重试，换个做法或说明需要审批”，不会说成是你拒绝的。

加上 `--events-jsonl <文件>` 可以把本次运行的执行追踪写成 JSON Lines（每行一个 JSON 对象），便于排查问题、统计花费和缓存命中率。交互模式和 `-p` 都可以使用：

```bash
uv run mewcode --events-jsonl run.jsonl -p "运行测试并修复失败的用例"
uv run mewcode trace show run.jsonl          # 按层级打印成树
uv run mewcode trace show run.jsonl --full   # 同时显示工具参数和输出
uv run mewcode trace check run.jsonl         # 检查轨迹规则：先读再改、改完运行检查等
uv run mewcode trace stats --days 7          # 汇总本项目 .mewcode/traces 里的追踪
uv run mewcode trace timeline run.jsonl      # 和会话记录合成一条时间线：说了什么 + 做了什么
```

过程日志记"做了什么、花了多少"，长内容会截断，不记模型回复；会话记录（`.mewcode/sessions/<会话>.jsonl`）记"说了什么"，内容完整。`trace timeline` 按工具调用编号把两份合在一起，会话记录默认按追踪里的会话编号自动查找，也可以用 `--session` 指定；`--json` 每行输出一条。

`trace check` 和 `trace stats` 的规则与指标说明见 [Agent 评测](evals/agent/README.md)。统计只在本机进行。

日志记录的内容：

- 每次调用模型写一条 `model_call`：未命中缓存的输入、命中缓存的输入（`cache_read_tokens`）、输出 Token、本次命中率和耗时（`duration_ms`，含调用内的自动重试）。
- 工具调用和结果写成 `tool_call`、`tool_result`。
- 每次权限检查的放行、确认或拒绝及原因写成 `permission_decision`；执行前复查拦下调用时也会记录。
- 用户对确认请求的回答写成 `permission_response`。`-p` 的 `permission_request` 还带有自动回答的结果。
- 压缩写成 `compaction`，含压缩前后的 Token、触发方式和原文文件路径。
- 每轮请求的开始和结束写成 `request_start`、`request_end`；用户回退（`/rewind`）写成 `rewind`，带撤销的消息条数。
- 子 Agent 和 Skill fork 的事件写进同一个文件。每条记录带 `agent_id`；`agent_start` 记录父 Agent，以及创建它的那次 Agent 工具调用（`parent_tool_id`）。
- 最后写一条 `run_end`，汇总所有 Agent 的总用量、整体命中率和按 Agent 分列的用量（`usage_by_agent`）。

文件以 0600 权限新建，路径已存在时拒绝覆盖。相对路径按启动目录解析，不受 `-C` 影响。文件里会有代码、工具参数和输出（长字符串截断到 2000 字符），不要提交到仓库。

也可以在用户配置 `~/.mewcode/config.yaml` 中设置 `trace: {enabled: true, retention_days: 7}`。开启后每次启动自动写到 `.mewcode/traces/<时间>-<会话>.jsonl`，超过保留天数的日志在启动时删除；Grep 和 Glob 不搜索这个目录。默认关闭。项目配置不能设置 `trace`，避免仓库在你不知情时开启记录。

日志不包含以下内容：压缩时生成摘要那次模型调用的用量；团队成员（teammate）的事件；`-p` 模式下主任务结束时仍在运行的后台子 Agent 的事件（日志已经关闭）。命令在系统沙箱内被内核拒绝时，只会体现在工具输出的报错文字中。

日志格式版本为 2。从这个版本起，`run_end` 的总用量包含子 Agent，和旧日志的统计结果不能直接对比。评测报告会用 `usage_scope` 区分 `all_agents`、`main_agent_only` 和两者混合的 `mixed`。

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

会话记录保存在工作目录的 `.mewcode/sessions/`，可用 `/session resume` 恢复。`-p` 非交互运行也会写会话记录，
但这类会话标记为非交互，长期记忆不会从中提取（队友进程、脚本和评测说的话不是你本人说的）。默认永久保留，
不会自动删除；不需要的会话用 `/session delete` 手动删除。需要按时间清理时，在个人
`~/.mewcode/config.yaml` 中设置保留天数，启动时会删除超过该天数未活动的会话（正在被其他进程
使用的会话不会删除）：

```yaml
session:
  retention_days: 90
```

该设置只能写在个人配置中，项目配置出现 `session` 段会报错，防止仓库配置删除你的会话历史。

删除会话（手动或按保留天数）时，会一起删除该会话的文件修改备份（`.mewcode/file-history/<会话>/`）、
长期记忆中的会话摘要和处理进度；已经整理进 `MEMORY.md` 的条目不会删除。如果删除时后台记忆整理正在运行，
摘要会在这次整理结束时删除。

### 4. 长期记忆

会话进行时不提取记忆。每次交互式启动后，MewCode 在后台处理本项目中已正常退出、或闲置超过
`idle_minutes`（默认 60 分钟）且没有被其他进程使用的旧会话：

1. 提取：按会话从新到旧、一次一个请求，把上次处理位置之后新增的对话发给当前模型，找出值得
   长期保存的内容。每条候选必须逐字引用对话原文；跨项目的用户记忆只能引用你本人说的话，
   不能来自文件或工具输出。常见格式的密钥会被替换为 `[REDACTED]`。用 `/rewind` 撤销的对话不会被提取；
   如果撤销的对话已经被提取过（例如恢复旧会话后再回退），从中提取的记忆会作为删除要求交给下一次整理，
   对应的会话摘要段落也会删除。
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

### 5. 项目指令与技能目录

MewCode 和 Codex、pi 等工具读同一套项目指令文件。每次启动按下面的顺序拼进系统提示词：

1. 从 Git 仓库根目录到当前目录，每一级的 `AGENTS.md`。同一级有 `AGENTS.override.md` 时用它代替 `AGENTS.md`（适合放不提交的本地说明）。不在 Git 仓库里时只读当前目录；不会读到主目录以上。这一组合计最多 32 KB，超出时先去掉上层目录的文件。
   当前目录以下的子目录里的 `AGENTS.md`（或 `AGENTS.override.md`）不在启动时读取：模型第一次用 `ReadFile`、`EditFile` 或 `WriteFile` 处理某个子目录里的文件后，下一次调用模型前，MewCode 把从当前目录往下、直到该文件所在目录的每一级说明追加到对话末尾，每个目录最多 32 KB，同一目录只追加一次。压缩把这段说明摘要掉后，再次处理该目录的文件时会重新追加。
2. 当前目录的 `MEWCODE.md` 和 `.mewcode/MEWCODE.md`。
3. 个人的 `~/.mewcode/AGENTS.md` 和 `~/.mewcode/MEWCODE.md`。

技能（Skill）依次从 `.mewcode/skills`、`.agents/skills`、`~/.mewcode/skills`、`~/.agents/skills` 和内置技能中查找，同名时先找到的生效。`.agents/skills` 和 `.mewcode/skills` 一样属于项目技能：技能自带的 Python 只在系统沙箱里运行。已存在的 `.agents/skills` 在沙箱内只读，`.agents` 下的其他内容仍可写。启动时不存在的 `.agents/skills` 在本次会话中不会被读取，下次启动才生效：它在沙箱里不受只读保护，一条命令就能创建它并写入技能。`.mewcode/skills` 不受这个限制，因为 `.mewcode/` 即使还不存在也是只读的。

加载目录形式的技能时，`LoadSkill` 会列出技能目录里的其他文件（如 `references/api.md`、模板），模型可以用 `LoadSkill(name=..., file="references/api.md")` 读取其中的文本文件，`offset` 用法与 `ReadFile` 相同。这样用户级和内置技能的附带文件也能读到，而 `ReadFile` 仍不能读取工作区外的文件。读取只限该技能目录内：绝对路径、`..` 和符号链接都会被拒绝；`.env`、密钥等敏感文件和其他工具一样需要审批，Plan 模式下直接拒绝。

系统提示词里只列出启动时找到的技能名称和描述，会话中不再改动，以免整段历史的提示词缓存失效。技能正文在模型调用 `LoadSkill` 或你输入 `/<技能名>` 时才读取，读的总是最新内容。会话中途新增、删除技能或修改描述后，下一次调用模型前，MewCode 会在对话末尾追加一份完整的最新技能列表，替换之前的列表；只改正文不会追加。新增技能的 `/<技能名>` 命令仍需执行 `/skill reload` 才能使用。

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

`turn_end` Hook 的输入还包含 `evidence`（本轮证据：`status`、`changed_files`、`checks` 等）和 `stop_hook_active`（本轮是否已经被 Hook 拦过一次）。同步执行的 `turn_end` Hook 可以拦住本轮结束：在最后一行输出 `{"decision": "block", "reason": "..."}`，或者设置 `reject: true` 后以非零退出码结束，`reason`（或输出）会作为下一条指令交给模型。为防止死循环，一次请求最多因此继续两次。例如"改了代码没跑检查就不准结束"：

```python
import json
import sys

context = json.load(sys.stdin)
evidence = context.get("evidence") or {}
if evidence.get("status") in ("unverified", "failed") and not context["stop_hook_active"]:
    print(json.dumps({"decision": "block", "reason": "先运行 pytest，再报告结果。"}))
```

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

前台命令没有填 `timeout` 时，最多等 `yield_seconds` 秒（默认 10，最多 30，做法参考 Codex 的
`exec_command`）：在这之前结束的，结果和以前完全一样；还没结束的，先把已有输出和任务编号交给模型，
命令作为受管任务继续运行，不会被停止。模型随后用 `ProcessOutput` 的 `wait_seconds`（最多 300 秒）
等它结束，命令一结束就立即返回；结果第一行是运行状态和退出码，正文只给上次读取之后的新输出，
不会把同样的输出反复发给模型。超过内存中保留的最后 64 KiB 时，会说明跳过了多少字节并给出完整日志路径。
在头几秒内按 Esc 或取消，照旧停止整个进程树；转为受管任务后按受管后台任务处理，退出 MewCode 时停止。
转到后台的命令仍在同一个沙箱策略下运行，不经过第二次授权。

填了 `timeout` 时仍是前台运行期限：一直等到期限，到期停止程序，不会转后台。
`ProcessOutput` 显式指定 `stream` 时保持原来的行为，返回该流最后 64 KiB。
允许使用 Bash 的自定义 Agent、队友和技能会自动带上 `ProcessOutput` 和 `ProcessStop`，
除非在 `disallowedTools` 中写明禁用。

完成检查也认得转到后台的检查命令：命令还在运行时记为"仍在后台运行，结果未确认"，
`ProcessOutput` 报告退出码后，按原命令和这个退出码记录。

## 后台 Agent 的进展与并发

后台子 Agent 和队友没有固定的运行时长上限，一直运行到完成、被 `TaskStop` 停止或团队解散。MewCode 会记录每个后台 Agent 最近一次进展（模型调用结束、工具调用开始或结束；命令运行中的输出心跳不算）。连续 15 分钟没有进展时，主 Agent 会收到一条通知，写明多久没有进展、最后在做什么，由主 Agent 决定继续等还是用 `TaskStop` 停掉；之后没有进展的间隔每次翻倍再提醒（30、60 分钟……最长 4 小时一次），有了新进展就重新计时。在邮箱里等消息的空闲队友不算没有进展。

同时运行的后台子 Agent 和队友合计最多 4 个，在独立终端窗格（tmux/iTerm）里运行的队友也计入，达到上限时再启动会直接返回错误，提示等待、停掉一个或自己完成。前台（同步）子 Agent 不计入：它们逐个执行，同一时刻最多一个。

```yaml
subagent_stall_minutes: 15   # 多少分钟没有进展就通知；0 表示不通知
max_concurrent_agents: 4     # 同时运行的后台 Agent 上限；0 表示不限制
```

这两项只在用户配置中生效。

## Agent 团队

主 Agent（lead）用 `TeamCreate` 建团队后，用任务板安排和分发工作：

1. 用 `TaskCreate` 把整体计划拆成任务，用 `blocked_by` 写清先后顺序，用 `write_scopes` 写明每个任务要改的文件或目录（目录以 `/` 结尾）；没有依赖关系的任务可以并行。两个可能同时进行的任务改动范围重叠时，任务列表和通知里会给出警告，但不加锁。
2. 用 `Agent(team_name=..., name=...)` 启动合适角色的队友。
3. 用 `TaskUpdate(assignee=...)` 分配任务。前置任务都完成时，程序立即通知被分配的队友；否则等前置任务完成后自动通知。
4. 队友每轮结束的回答自动送回 lead。lead 收到的通知末尾附有任务板快照：可派发的任务、空闲队友（以及谁已经排了下一项任务）、因前置任务失败或取消而受阻的任务。lead 据此一次派出所有能开始的任务，或改写、新增、改派、取消（`cancelled`）任务。

5. 建团队时用 `TeamCreate(goal=..., acceptance=...)` 写明目标和验收标准。所有任务都结束后，通知会提示 lead 对照验收标准检查（可以派 Verification 队友），并用 `TeamReview` 记录结论：
   - 通过：计划结束，任务板不再接受新任务或派发；lead 汇总回复用户。队友保留下来（空闲时不调用模型，并带着各自的上下文）：用户提出新需求后，lead 用 `TeamGoal` 设定新目标，把任务优先派给做过相关工作的队友。只有在用户提出新需求后的那一轮才能重开计划，lead 不能自己重开。用户要求结束团队，或新需求和团队无关时，lead 才用 `TeamDelete`：它先通知空闲队友退出，等几秒，再强制停掉剩下的；有队友正在干活时拒绝删除。交互模式退出和 `-p` 结束时会自动清理团队。
   - 不通过：记一次失败，lead 新增修复任务继续。失败达到 `team_max_review_failures` 次（默认 3）时计划暂停，任务板同样拒绝新任务和派发，lead 需要把失败原因告诉用户。
   - 暂停的计划只能在用户回复后的那一轮用 `TeamGoal` 重新打开（同时清零失败次数）；团队通知触发的轮次不行，防止 lead 自己清零后无限重试。

```yaml
team_max_review_failures: 3   # 项目配置只能调低，不能调高
team_wait_timeout: 1800       # 可选，-p 模式最多等队友多少秒；默认不设置，有活就一直等。项目配置只能调短
```

队友默认在 MewCode 进程内运行（交互模式和 `-p` 都是），和 lead 在**同一个项目目录**里工作，不会为它们创建 worktree：彼此的修改立即可见，依赖任务和验收看到的就是最终代码，不需要合并。两个 Agent 改同一个文件时：
- 读过之后文件又被别人改了，这次修改会被拒绝，需要重新读取，不会覆盖别人的修改；
- 另一个 Agent 在尚未结束的那一轮里改过这个文件，也会被拒绝，等它这一轮结束后才能改（这样 `/rewind` 才知道该恢复谁的版本）。

用命令行写文件（如 `sed -i`）不经过这两项检查。配置 `teammate_mode: tmux` 时（只在交互模式下生效），队友改为在 tmux/iTerm2 窗格中作为独立进程运行，各自在 worktree 里工作，改动需要自行合并；这种方式不再维护。

lead 派完任务后由程序结束它的这一轮：在 lead 的某一步之后，如果任务板上已经没有能开始但还没派出去的任务，并且有队友在干活（或还没取走分给它的任务消息），lead 会再得到一次不能调用工具的回复机会，告诉用户派出了什么，然后这一轮结束。有队友汇报等着处理、有任务因前置任务失败而受阻、任务分给了还没启动的队友，或所有任务都已结束（进入验收）时，不会结束。之后队友每次汇报都会唤醒 lead：交互模式在 lead 空闲时处理通知；`-p` 模式只要还有队友在干活或有未读的任务消息就继续等待，默认不限时，需要上限时设置 `team_wait_timeout`。

每个进程内队友的对话记录（检查点数据库里的记录和工具输出缓存）记在团队成员信息里，删除团队时一并删除；交互模式退出和 `-p` 结束时会停止队友并删除团队。

队友把任务标为 `completed` 时，任务会附上该队友本轮的证据（见"完成检查"），任务板显示为"证据：改动后的检查通过（`pytest` → 退出码 0）"或"证据：改动后没有运行检查"。lead 用 `TeamReview(passed=true)` 验收时，如果有已完成任务缺少"检查通过"的记录，而 lead 本轮也没有运行全部通过的检查，会先被提醒去运行验收标准里的检查；lead 核实后可以在 `findings` 里写明命令和结果，并设置 `confirm_unverified=true` 通过。`completion_check: off` 时不记录证据，也不提醒。

lead 的 `TaskList` 同时列出目标、验收状态、任务（含改动范围）和成员（角色、状态、当前任务）。`SendMessage` 用于追加说明和调整计划。
任务在前置任务完成前不能认领，也不能设为 `in_progress`。lead 的这几个工具不会被一次性子 Agent 继承。
是否建团队、开几个队友、怎样拆任务，仍由模型自己决定；程序只负责通知、依赖检查和状态记录。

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

## 会话目标、插话与后续任务

- `/goal <目标>`：显式设置目标并跨轮继续推进。默认没有轮数或 token 用量上限；验证完成、同一卡点连续出现三轮、用户暂停或执行失败时停止。普通对话不会自动创建目标。
- `/goal status|pause|resume|clear`：查看、暂停、继续或清除目标。恢复会话时会读回目标；恢复自动续跑需要用户使用 `/goal resume`。
- 可选限制：`/goal --max-rounds 30 --token-budget 100000 <目标>`。用户配置中的 `goal.max_rounds`、`goal.token_budget` 默认均为 `0`（不限）；项目配置只能收紧已有上限。token 用量沿用缓存读取按十分之一计入的方式，正在执行的一次模型请求可能超过剩余预算。
- 非交互运行：`mewcode --goal "完成任务并验证"`；可选 `--goal-max-rounds N` 和 `--goal-token-budget N`。原有的 `--max-time`、`--max-tokens` 仍是每轮请求的限制。
- 工作时直接输入文字，可在下一次模型调用前补充要求。输入会作为用户消息保存；同时暂停目标的自动续跑，完成当前补充要求后可用 `/goal resume` 继续。Esc 取消当前轮并暂停目标。运行中输入命令会先询问是否取消当前轮。
- 终端界面内部出错（按键处理、状态栏等界面刷新、后台任务里没人处理的异常）时，界面不会停住：屏幕上显示一行“内部错误”，同一个错误只显示一次，完整调用栈写入 `.mewcode/debug.log`。插话没送达时，输入的文字会放回输入框；暂停目标失败不影响 Esc 取消当前轮。
- `SendMessage` 可以按任务 ID 或唯一名称给一次性后台子 Agent 发消息。运行中的子 Agent 在下一次模型调用前收信，已经结束或中断的子 Agent 会保留对话继续一轮；继续执行仍受并发上限约束。队友同名时优先解析队友。
- `TaskStop` 的 `mode: interrupt` 只中断一次性子 Agent 当前轮，保留其对话；默认 `stop` 关闭它。队友继续使用原有的停止流程。保留的子 Agent 资源在主会话退出时统一释放。
- `/review` 在独立上下文中只报告可确认的新增缺陷，标注 P0–P3 和代码位置；不再输出风格建议或正面反馈。

OpenAI 兼容接口会保存流式及非流式 `reasoning_content`，显示推理内容，并在工具调用和恢复对话后的请求中回传。支持该字段的兼容接口可设置 `thinking: true`（发送 `thinking.type: enabled`），并可设置 `reasoning_effort`；具体可用档位取决于服务商。官方 OpenAI 接口继续使用自身的推理参数，Anthropic 的原有配置保持原样。DeepSeek 的字段要求见[官方推理模式说明](https://api-docs.deepseek.com/guides/thinking_mode/)。

## 安全提示

- 不要把 API 密钥、访问令牌或私有配置提交到仓库。
- 使用 MCP、Hook、Shell 工具和自动允许权限前，请确认当前项目和配置来源可信。
- 在执行可能删除文件、覆盖配置或推送代码的任务前，优先保持 `default` 或 `acceptEdits` 模式，并审阅每次权限请求。
