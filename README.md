# monitorAgent

用于监测任务执行与账户额度。工作台可[查看执行统计并追溯事件](docs/operations.md#统计与分析)。缺少任务级用量时，Token 和费用显示未知。

在同一台电脑上监测一个 Codex 任务，通过官方 App Server 查询账户的 5 小时和周额度、查找和观察本地线程，并在额度恢复后从原线程继续。适合晚上交给 Codex 执行一个有明确完成标准的任务。

## 新会话续开发提示词

在 Codex 或 Antigravity 中打开 monitorAgent 项目，复制以下内容作为新会话的第一条消息。

```text
请先阅读 AGENTS.md、docs/progress.md、docs/roadmap.md 和 docs/implementation-plan.md，了解项目架构、当前进度和版本规划。核对 Git 最新提交，从尚未完成的任务继续开发，保持 macOS 和 Windows 兼容，每次开发结束后同步更新进度文档及变更记录。
```

## Antigravity 接力（可选）

在「发起任务」选择新会话、直接执行，勾选「启用 Antigravity 接力」。CLI 配置使用 `"antigravity": true`。默认关闭，适用于 macOS 和 Windows 上的独立 Git 工作区。详见 [安装、运行与故障恢复](docs/relay.md)。

开启接力后可选设接力次数、连续无改动次数和任务总时限，默认均为 0（不限）。用 `python monitor.py check-agy` 检查当前解释器能否找到 agy 及所需参数。详见 [预算与动态等待](docs/quota-strategy.md#接力预算与动态等待)。

V0.6 可在「按任务类型分配」中选择开发、文档、测试或审核。默认关闭类型分配。文档和测试可能在额度耗尽前发送给 agy，详情见[分配条件](docs/quota-strategy.md#按任务类型分配)。运行 `python3 compare_routes.py`（Windows 用 `py -3 compare_routes.py`）可离线比较同组任务。

## 并行批次（可选）

使用 [批次配置示例](batch.example.json) 和 [并行运行手册](docs/parallel.md) 在独立 Git worktree 上执行多个新任务。无依赖项并行，依赖项等待前置任务完成集成和复测。发生冲突时停止自动合并并保留现场。原工作台队列保持串行。

## V1.0 发布准备

工作台提供离线备份、校验与还原命令 `python -m dashboard.backup`。升级前先停机备份，使用独立副本验证，回退时配对旧代码与升级前数据。备份可能包含密钥和任务原文，请保存在仓库外。详见[升级与回退、兼容矩阵及已知问题](docs/release.md)。双平台实机长跑和真实接力仍待验收。

## 开发与交接

换设备先看 [当前进度](docs/progress.md) 和 [跨平台同步](docs/cross-platform.md)。开发前阅读 [协作约定](AGENTS.md)。

- 规划与验收见 [版本路线](docs/roadmap.md)、[变更记录](CHANGELOG.md)、[测试矩阵](docs/testing.md) 和 [优化方案](docs/optimization.md)。
- 执行机制见 [编排架构](docs/agent-orchestration.md)、[状态机](docs/state-machine.md)、[交接协议](docs/handoff-protocol.md)、[额度策略](docs/quota-strategy.md) 和 [上下文管理](docs/context-management.md)。

## 网页控制台

本地网页提供任务列表、立即监测、一次或每日跨午夜排期、暂停、额度总览和事件记录。后台继续使用项目已有的命令行监测逻辑。完成构建后，用 `python -m dashboard` 启动并打开 [本机控制台](http://127.0.0.1:8765)。

「项目工作台」把 Codex 项目树、任务详情和计划验收放在一起。选中项目或会话后点「发起任务」，可新建绑定所选项目的会话、向原会话发送指令，或先保存并审核计划草稿。原会话正在执行时，可保留回合并保存草稿、确认停止后发送，或改用新会话。关闭网页后，控制台服务和桌面端仍在运行即可继续观察。原生 Goal 的启动、暂停和恢复通过 Codex 桌面端。操作见 [工作台手册](docs/operations.md#日常操作)。

「计划与验收」支持按行引用需求文档、保存草稿和提交计划。选新会话时，执行项由队列派发，可按阶段记录验收证据和依赖。选原会话时，保存后的执行项和验收条件可整理成一条指令，经再次确认后发给同一会话。

已提交任务首次派发前会复核引用的文档。若文件变化，计划运行会显示待核对的路径。可以恢复原文件后重新核对，也可以明确选择沿用已保存的需求片段。额度恢复后的续跑默认关闭，可按任务设置上限。相同草稿版本重复提交会返回已有任务。

打开「持续执行，额度恢复后自动续跑」后，计划可在自然刷新后继续原任务。调度器要求 5 小时和周额度都可用，已有排期仍生效。每个执行阶段结束时，控制台会将验收标准、检查结果和手动复核清单写入项目的 `docs/acceptance/`。可按阶段在网页填写实际检查程序和参数，例如 `python -m unittest discover -s tests`。提交会授权在选定项目内运行这些程序。检查全部通过后自动放行依赖项。失败、缺少检查或无法生成报告时可在控制台人工核对。

如需从本轮任务要求生成草稿，将 [planner.example.json](planner.example.json) 复制为控制台数据目录中的 `planner.local.json`。默认路径是 `.dashboard/planner.local.json`。填写 `url`、`model` 和 `api_key`。其中 `url` 为供应商完整的 HTTPS `/chat/completions` 地址。保存后刷新控制台，配置会在生成草稿时自动读取。密钥保存在本机的忽略文件中。若文件缺失或三个字段均为空，仍可使用原有的 `MONITOR_PLANNER_URL`、`MONITOR_PLANNER_MODEL` 和 `MONITOR_PLANNER_API_KEY` 环境变量。编排模型接收本轮输入、所关联会话的状态和所选文档片段。

- [实施计划](docs/implementation-plan.md)
- [技术说明和服务器准备清单](docs/architecture.md)
- [安装、操作、备份和排错](docs/operations.md)
- [Codex 对话编排和第三方模型设计](docs/chat-orchestration.md)

## 选择运行方式

| 方式 | 适用情况 | 做法 |
| --- | --- | --- |
| Codex 原生 Goal | 已在 Codex 里开始长任务，想先用内置能力 | 用 `/goal` 给出目标和验收标准。账户界面的 **Allow your assistant to use resets** 可授权 Codex 在满足条件时使用已有重置卡。 [Goals](https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex) · [重置卡规则](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex) |
| 本仓库的本地监测器 | 要按实际刷新时间继续同一线程，并查看任务事件 | 让监测器新建并管理线程，或让它接入与现有会话相同的 App Server。 [App Server](https://learn.chatgpt.com/docs/app-server) |
| 独立 API 执行器 | 需要另一家模型直接接手编程，并愿意使用其独立的计费和任务状态 | 用另一执行器读写经过审查的任务交接文件。第三方状态摘要不执行代码。Antigravity 接力使用独立的官方 CLI 开关。 |

## 从另一台电脑使用

需要 Python 3.10+ 和较新的 Codex CLI。额度和 Goal 依赖 `ordinaryUsageAllowed` 与 `thread/goal/get`。macOS、Linux 和 Windows 都可以用本地 stdio 模式。和现有运行中会话共享 Unix socket 的方式适用于 macOS、Linux。

1. 执行 `git clone https://github.com/yhongliang/monitorAgent.git`，进入 `monitorAgent` 目录。安装 Codex CLI 后运行 `codex login`，用自己的 ChatGPT Plus 账户登录。
2. 执行 `python3 monitor.py status`，确认能读取 5 小时、周额度和官方的 `allowed` 标志。
3. 复制 [job.example.json](job.example.json) 为 `job.local.json`，填写本机工作目录 `cwd` 和任务 `prompt`。相对路径以配置文件所在目录为准。
4. 用 `python3 monitor.py run job.local.json` 运行。Windows 可将 `python3` 换成 `py -3`。当 Codex CLI 不在 PATH 时，把 `--codex /path/to/codex` 放在子命令前。

启动后，程序在 `.monitor-state/` 记录线程 ID、已确认的回合、续跑次数和重置请求，重复运行同一配置会读取已有进度。用新配置文件名开始另一项任务。状态、账户登录和工作目录都位于本机。另一台电脑可以用自己的项目路径新建任务，历史线程需要在保存其会话的那台机器上访问。

macOS 可以让监测进程运行时阻止空闲睡眠，并将输出追加到本地日志。

```bash
caffeinate -i python3 -u monitor.py run job.local.json >> monitor.log 2>&1
```

保持机器通电、联网且处于唤醒状态。合盖睡眠或关机期间，等待刷新和续跑会暂停。长期部署可以由本机的进程管理器启动同一命令。

## 接管已有会话

运行中的会话需要和监测器连接到同一个 App Server，才能看到真实运行状态。共享模式需要在监测器使用的 Python 环境中安装 `websockets`。可用以下方式启动共享服务并连接 Codex CLI。

```bash
python3 -m pip install 'websockets>=14,<17'
mkdir -p .monitor-state
codex app-server --listen "unix://$PWD/.monitor-state/codex.sock"
# 以下命令在另一个终端执行。
codex --remote "unix://$PWD/.monitor-state/codex.sock"
python3 monitor.py threads --socket .monitor-state/codex.sock
python3 monitor.py status --socket .monitor-state/codex.sock --thread YOUR_THREAD_ID
```

把配置的 `prompt` 设为 `null`，填写 `thread_id`、同一个 `socket` 和匹配的 `cwd`。程序会等待运行中的回合，遇到审批或交互请求则由用户在 Codex 中处理。已有本地会话已经关闭、确认没有其他客户端使用它时，可将 `allow_detached_resume` 设为 `true` 并省略 `socket`。默认的 `threads` 能列出本机账号可见的会话记录。独立 App Server 读到的 `notLoaded` 无法代表桌面端的实时状态。对同一线程只运行一个监测器，监测期间避免手动发起新回合。

监测器仅在普通回合因 `usageLimitExceeded` 停止，或原生 Goal 进入 `usageLimited` 时发起续跑。一个普通回合完成后监测结束，原生 Goal 的后续回合由 Codex 调度。手动中断、其他回合失败、Goal 被暂停或耗尽自己设定的预算时，需要打开原会话检查。可在任务提示里写明多个子任务的执行顺序和验收标准。

## 额度和重置卡

- 监测器按服务返回的 `resetsAt` 安排查询。短时窗和周时窗都要有余额，且服务明确允许普通用量，才会发送任务。如果服务只给百分比或返回 `allowed: null`，程序会等待确认。 [App Server 额度接口](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt) · [5 小时及周额度说明](https://help.openai.com/en/articles/20001516-managing-usage-with-gpt-6-astra-in-work-and-codex)
- 自动兑换已关闭。网页和 CLI 只读取可用卡数，任务按实际额度等待自然刷新。旧配置中的兑换预算不参与执行。旧请求若有未确认结果，任务暂停待人工核对。 [账户重置说明](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex)

## 接入第三方线上模型

将 `reviewer` 替换成以下结构，并在启动监测器的终端设置 API 密钥环境变量。

```json
{
  "url": "https://api.example.com/v1/chat/completions",
  "model": "provider-model-name",
  "api_key_env": "MONITOR_REVIEW_API_KEY"
}
```

填写供应商文档中的 OpenAI 兼容 Chat Completions HTTPS 地址和模型名。供应商收到状态类型、最近回合状态以及适用的额度数字与刷新时间。项目路径、源代码、原始提示和会话内容保留在本机。第三方返回内容只进入日志，续跑由本地条件及官方接口决定。接口异常会写入日志，监测继续。

## 验证与排错

```bash
python3 -m unittest discover -s tests -p 'test_monitor.py' -v
```

- `status` 先验证只读连接，`threads` 再验证会话可见性。CLI 登录账户、工作目录和会话所在机器需对应。
- 监测器派发的普通回合使用 `workspace-write`、关闭沙箱网络且不自动批准交互请求。原生 Goal 续跑使用 Codex 对该 Goal 保存的权限设置。请在可信且明确范围的项目目录运行。
- 如果 RPC 断开导致一条任务派发是否生效无法确定，程序会保留状态并退出。查看原会话来确认 Codex 是否收到任务，再用新配置接管会话。上一次派发可能已被服务接收。
- `run` 退出码 `0` 表示已完成，`2` 表示需要人工查看，`1` 表示监测报错，`130` 表示用户停止监测。

Git 忽略 `*.local.json`、`.env`、运行状态和日志。
