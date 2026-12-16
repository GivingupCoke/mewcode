# 模型与配置

[返回首页](../README.md) · [团队协作](teams.md) · [源码导览](../CONTRIBUTING.md#源码导览)

## 模型服务

MewCode 从 `~/.mewcode/providers.yaml` 读取模型服务。启动时默认使用列表中的第一项。每项的 `name` 必须唯一，`model` 填服务商提供的模型标识。请选择支持工具调用的模型。

| 服务 | `protocol` | 接口 | 默认密钥环境变量 |
| --- | --- | --- | --- |
| OpenAI | `openai` | Responses | `OPENAI_API_KEY` |
| Anthropic | `anthropic` | Messages | `ANTHROPIC_API_KEY` |
| OpenAI 兼容服务 | `openai-compat` | Chat Completions | `OPENAI_API_KEY` |

[首页](../README.md#快速开始)给出了 OpenAI 示例。使用 Anthropic 时，替换模型名并在启动 MewCode 的终端设置 `ANTHROPIC_API_KEY`。

```yaml
providers:
  - name: anthropic
    protocol: anthropic
    base_url: https://api.anthropic.com
    model: YOUR_MODEL_ID
```

使用兼容服务时，把示例地址换成服务商给出的 API 基础地址。请确认地址和密钥属于同一服务，避免把 OpenAI 的密钥发送给其他服务商。

```yaml
providers:
  - name: compatible
    protocol: openai-compat
    base_url: https://example.com/v1
    model: YOUR_MODEL_ID
```

如果同时使用多个服务，把它们放在同一个 `providers` 列表中。每项可单独设置 `api_key`，该值优先于环境变量。请将含有密钥的文件保存在个人目录，限制读取权限，不要提交到仓库。

## 配置文件

| 位置 | 用途 |
| --- | --- |
| `~/.mewcode/providers.yaml` | 模型服务和密钥，仅允许顶层字段 `providers` |
| `~/.mewcode/config.yaml` | 个人偏好、权限、预算、会话保留和长期记忆 |
| `.mewcode/config.yaml`、`.mewcode/config.local.yaml` | 项目设置及对已配置服务的模型选择 |
| `.mewcode/rules.yaml`、`.mewcode/rules.local.yaml` | 工具权限规则 |
| `~/.mewcode/mcp.yaml`、`.mewcode/mcp.yaml`、`.mewcode/mcp.local.yaml` | 外部工具服务和授权策略 |
| `.mewcode/hooks/hooks.yaml` | 在指定事件发生时运行的脚本 |

从旧版升级时，请把 `config.yaml` 中的 `providers` 移到用户目录的 `providers.yaml`，MCP 配置移到单独的 `mcp.yaml`。启用项目配置前请检查内容并确认信任。项目配置受用户设置的沙箱限制和预算上限约束。

### 预算与检查

例如，在 `~/.mewcode/config.yaml` 中限制每次请求的时间与用量，并保留 90 天会话。

```yaml
budget:
  max_request_seconds: 600
  max_request_tokens: 50000
completion_check: annotate
session:
  retention_days: 90
```

- `completion_check: annotate` 默认在回答后列出改动和检查结果。设为 `require` 时，如果修改后没有运行检查、检查失败或结果未知，运行时会要求助手再次核对。
- 启动时可用 `--max-time` 和 `--max-tokens` 调整请求预算。持续目标还可用 `--goal-max-rounds` 和 `--goal-token-budget` 限制总轮数和用量。
- 大型工具输出会保存到本地，会话里保留预览和引用。接近模型上下文上限时，MewCode 会压缩较早的消息并保留近期对话。

## 权限与沙箱

输入 `/permissions` 查看当前模式。首次打开陌生仓库时，可以用 `/plan` 先阅读和规划，检查计划后再用 `/do` 返回执行模式。

- **Linux 和 WSL** 使用 Bubblewrap 隔离命令。系统沙箱生效时，沙箱内的命令默认无法联网，模型请求仍会发送给配置的服务商。`Default` 和 `Accept Edits` 模式下，普通命令可以在沙箱内自动执行。敏感资源和破坏性操作等仍可能被拦截或要求审批。
- **原生 Windows** 当前没有系统沙箱后端。路径检查、命令分析和审批仍然生效。常规模式下，未启用系统沙箱时，只有能证明只读的命令才可自动放行。
- **沙箱启动失败** 时，先检查 `bwrap` 是否可用，以及容器是否允许创建隔离环境。交互启动可能询问是否继续，脚本无法回答。只有在理解风险且配置允许的情况下，才考虑使用 `--allow-no-sandbox`。`Full Access` 会放开普通权限规则和沙箱限制。

## 项目指令与扩展

- **项目约定**　MewCode 从 Git 根目录到工作目录依次读取 `AGENTS.md`，也支持 `AGENTS.override.md` 和 `MEWCODE.md`。首次处理子目录中的文件时，还会加载路径上的子目录指令。
- **Skill**　把可复用的步骤写成技能，存入项目的 `.mewcode/skills` 或 `.agents/skills`。模型先看到名称和描述，按需加载正文和附带文件。也支持用户级和内置技能。
- **MCP**　通过模型上下文协议接入外部工具。在 `mcp.yaml` 中配置 `version`、`default_policy` 和 `servers`。目前由交互式入口注册 MCP 工具。
- **Hook**　脚本通过标准输入接收 JSON。可用 `pre_tool_use` 在调用前检查请求，用 `turn_end` 在一轮结束时检查执行记录。使用固定脚本和独立参数传入数据。

## 自动化与排查

从 MewCode 仓库运行以下命令，无需模型密钥即可查看工具列表和参数。这两条命令也会初始化沙箱。如果容器禁止挂载新的 `/proc`，自检可能失败。可以先运行 `uv run mewcode --help` 确认安装，再到支持 Bubblewrap 的环境中使用工具。

```bash
uv run mewcode tool --list
uv run mewcode tool ReadFile --schema
```

配置模型后，可把一次任务的执行过程写到新的日志文件中。若已存在同名文件，请换一个文件名。

```bash
uv run mewcode --output json --events-jsonl run.jsonl -p "找到本项目的测试入口"
uv run mewcode trace show run.jsonl
uv run mewcode trace check run.jsonl
```

`trace check` 会检查先读后改、修改后是否执行检查等规则。`trace timeline` 可按工具调用对齐执行记录和对话。脚本模式与后台子任务无法交互审批，需要人工确认的调用通常会被拒绝。

会话和工具结果保存在工作区的 `.mewcode/` 下。用 `/resume` 继续对话，用 `/memory` 查看从历史会话提取的偏好和项目知识。分享日志前请检查其中是否包含代码、路径或凭据。
