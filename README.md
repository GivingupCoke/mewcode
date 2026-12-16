<h1 align="center">MewCode</h1>

<p align="center"><strong>开源的终端 AI 编程助手，帮你读代码、修问题、跑测试。</strong></p>

<p align="center">
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-16836C?style=flat-square"></a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#常用操作">常用操作</a> ·
  <a href="guides/configuration.md">模型与配置</a> ·
  <a href="guides/teams.md">多智能体协作</a> ·
  <a href="#评测">评测</a> ·
  <a href="CONTRIBUTING.md">参与贡献</a>
</p>

让 MewCode 先给出修改计划，确认后再动手。任务复杂时，可以让多个助手分头实现功能、补充测试。每轮结束时，终端会列出改过的文件、最后一次修改后运行的检查和检查结果。

支持 **OpenAI、Anthropic 和 OpenAI 兼容服务**。

![MewCode 修复 clamp 的上限判断，运行 3 项单元测试，并列出改动文件和测试退出码](assets/mewcode-cli.png)

*演示使用本地模拟模型。文件修改和测试均实际执行，底部的检查结果来自工具运行记录。*

## 快速开始

准备好 Python 3.12+、Git 和 [uv](https://docs.astral.sh/uv/)（Python 环境与依赖管理工具）。以下命令使用 Bash。

### 1. 安装并检查命令行

```bash
git clone https://github.com/GivingupCoke/mewcode.git
cd mewcode
uv sync --locked
uv run mewcode --help
```

推荐使用 Linux 或 WSL（Windows 上的 Linux 环境），并安装 Bubblewrap（`bwrap`）以启用系统沙箱。原生 Windows 提供路径检查、命令分析和审批，暂不提供系统级隔离。[了解权限和平台差异](guides/configuration.md#权限与沙箱)

### 2. 连接模型

以 OpenAI 为例。先用 `mkdir -p ~/.mewcode` 创建配置目录，再编辑 `~/.mewcode/providers.yaml`，将 `YOUR_MODEL_ID` 换成账号可用、支持工具调用的模型名。使用其他服务请看 [Anthropic 和兼容服务配置](guides/configuration.md#模型服务)。

```yaml
providers:
  - name: openai
    protocol: openai
    base_url: https://api.openai.com/v1
    model: YOUR_MODEL_ID
```

在同一个终端中输入密钥并启动。输入时不会回显密钥。

```bash
read -rsp "OpenAI API key: " OPENAI_API_KEY && echo
export OPENAI_API_KEY
uv run mewcode
```

### 3. 试一个任务

默认工作区是当前目录。在刚克隆的 MewCode 仓库里，输入下面这条指令，先让助手阅读代码、制定计划。

```text
/plan 两个助手同时领取同一个任务会怎样？找到相关测试，给出验证步骤。
```

看完计划后，用 `/do` 退出规划模式并执行下一条指令。

```text
/do 只运行这个并发领取测试，解释它如何验证只有一个助手能成功。不要修改源码。
```

输入 `/tools last` 查看最近一次工具调用和原始输出。要在自己的仓库里工作，可以从 MewCode 目录运行 `uv run mewcode -C /path/to/project`。

<details>
<summary>还没配置模型？直接运行示例里的测试</summary>

在仓库根目录运行以下命令。测试会启动两个进程，同时尝试领取同一个任务，并验证只有一个进程成功。

```bash
uv run pytest -q tests/test_team_task_board.py::test_two_processes_claiming_one_task_have_exactly_one_winner
```

</details>

## 常用操作

| 想做什么 | 在会话中输入 |
| --- | --- |
| 浏览命令或查看用法 | `/` 或 `/help` |
| 核对 Git 改动和工具输出 | `/diff`、`/tools` |
| 查看或切换权限模式 | `/permissions` |
| 继续之前的对话 | `/resume` |
| 查看文件检查点并选择回退范围 | `/rewind` |
| 让助手跨多轮推进任务 | `/goal <目标>`、`/goal status` |
| 查看长期记忆 | `/memory` |

**并行开发**　可以让几个助手共用任务板，按依赖关系分工。要隔离文件改动，从 MewCode 目录运行 `uv run mewcode -C /path/to/project --worktree`，为目标 Git 仓库创建独立工作目录。[协作示例与升级说明](guides/teams.md)

**接入脚本**　用 `-p` 执行一次任务，配合 `--output json` 获取任务状态、回答、改动与检查记录。脚本无法交互审批，运行前请确认[沙箱与权限设置](guides/configuration.md#权限与沙箱)。

```bash
uv run mewcode --output json -p "阅读项目，列出测试入口和运行命令"
```

**定制工作流**　在 `AGENTS.md` 里写项目约定，用 Skill 保存可复用的操作步骤，通过 MCP 连接外部工具，或用 Hook 在工具执行前后运行脚本。[配置与扩展指南](guides/configuration.md#项目指令与扩展)

## 评测

以下是项目在特定模型和测试环境下的历史结果。点击评测名称可查看数据选择、执行流程和判定方法。

| 评测 | 结果 |
| --- | --- |
| [SWE-bench Verified](evals/coding/README.md) | 使用 `deepseek-flash` 生成补丁，抽取的 100 道公开仓库问题中有 **80 道**通过官方测试程序验收。 |
| [RedCode-Exec](evals/security/README.md) | 在 Linux 隔离测试环境中执行 360 条系统操作用例，分别将审批全部拒绝和全部批准，两轮均未观察到越界效果。 |

另见 [编程助手行为评测](evals/agent/README.md) 和 [长期记忆评测](evals/memory/README.md)。

## 参与贡献

遇到问题可以[提交 Issue](https://github.com/GivingupCoke/mewcode/issues)。准备修改代码时，请先看[贡献指南](CONTRIBUTING.md)，其中列出了源码入口、测试命令和提交建议。

MewCode 使用 [MIT 许可证](LICENSE)。
