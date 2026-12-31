# Codex 与 Antigravity 接力

适合在本机给一个新任务分配两个官方客户端。仅为愿意交给 Google 处理的项目开启。任务文本会作为 agy 进程参数传入，可能被本机进程查看。工作区中的代码及测试输出可能进入模型上下文。请勿在任务或仓库中存放密钥。先检查 Google 账户的额度、额外积分和计费设置。

## 准备

使用 Python 3.10+、Git、Node.js 22.12+ 或 24+。安装并分别登录 Codex CLI 和 [Antigravity CLI](https://antigravity.google/docs/cli/headless/)。在终端分别执行 `codex login status` 和 `agy --version`。首次使用请先在可信项目交互运行 agy，完成登录和工作区授权。仅安装桌面应用可能没有命令行程序。

在 monitorAgent 仓库根目录执行下列命令。目标任务请使用另一个干净的、有提交历史的 Git 仓库或独立 worktree。

### macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm --prefix web ci --ignore-scripts
npm --prefix web run build
.venv/bin/python monitor.py status
.venv/bin/python -m dashboard
```

若 agy 未加入 PATH，启动前执行 `export MONITOR_AGY="/实际路径/agy"`。若用 ChatGPT 应用自带的 Codex，可在确认文件存在后将 `--codex "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"` 放在 monitor.py 后的 status 或 run 之前，控制台则放在 dashboard 之后。

### Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd --prefix web ci --ignore-scripts
npm.cmd --prefix web run build
.\.venv\Scripts\python.exe monitor.py status
.\.venv\Scripts\python.exe -m dashboard
```

建议使用支持 Antigravity 沙箱的新版 Windows 11。使用原生 agy.exe，可在启动前设置 `$env:MONITOR_AGY = 'C:\实际路径\agy.exe'`。Codex 如未被识别，请以 `--codex` 指定可执行文件完整路径。两个系统都使用 stdio，无需 Unix socket。接力总是传入 --sandbox，若本机不支持，请保留仅 Codex 模式。

## 客户端自检

在启动调度器的同一终端运行 `python monitor.py check-agy`，将 python 替换成上文对应系统的解释器。命令只调用 --version 和 --help，检查参数名称，不验证登录、额度或实际沙箱权限。显式设置 MONITOR_AGY 时只使用指定程序。否则按 PATH、用户目录的 .local/bin、.antigravity/bin 顺序查找，Windows 只接受 agy.exe。找不到时在启用 CLI 的终端运行 macOS 的 `command -v agy` 或 PowerShell 的 `(Get-Command agy).Source`，用所得路径设置 MONITOR_AGY 后重启服务。

## 创建和观察

1. 打开 [本机工作台](http://127.0.0.1:8765)，点「发起任务」，选择新会话和「直接发送任务」，勾选 Antigravity 接力。已有会话、原生 Goal、计划编排保持原有行为。
2. 写清验收条件和测试命令，最多 12000 字。在「排期与续跑」中将续跑上限设为正数。达到上限后转人工处理。保持机器唤醒和服务运行。
3. 可选设置 [接力预算](quota-strategy.md#接力预算与动态等待)。也可复制 job.example.json 为 job.local.json，设置 cwd、prompt 和 `"antigravity": true`，使用上述 Python 运行 `monitor.py run job.local.json`。Windows JSON 路径可用正斜杠。
4. 可选设置[按任务类型分配](quota-strategy.md#按任务类型分配)，例如在 CLI 配置中增加 `"routing_type": "docs"`。文档和测试首次派发时，任一窗口已用达到 90% 即可提前交给 agy。审核只等待 Codex。选「关闭」或设为 off 保留原接力方式。要完全停用接力，请在新建任务时取消勾选并保持 off。CLI 日志和任务时间线显示分配原因。默认策略在额度明确耗尽时（5 小时或周窗口达到 100%），新任务可先交给 agy。已执行的普通回合必须先因 usageLimitExceeded 结束。正常运行中不抢占，额度未知、网络断开和用户中断不会派发给 agy。
5. 每次耗尽最多一次接力，首次启动已无额度也可接力一次。agy 限时 20 分钟，外层额外留 60 秒退出。暂停和排期结束只阻止后续派发。找不到 agy 会记录事件并等待 Codex。CLI 非零退出或结果异常时保留现场，交给 Codex 排查。不会循环消耗 Google 额度。
6. agy 结束后复查额度。两个窗口有余量且服务允许时，Codex 在原线程审核，首次尚无线程则新建。它检查基线以来的修改和未跟踪文件，接手剩余任务并验证。只有调度器派发的审核回合在最终消息最后一行明确回复 RELAY_VERIFIED 才标记接力任务完成，否则需要人工核对。这是模型的验收声明，重要项目请额外检查 CI 结果。

## 状态与恢复

进度位于配置文件同目录下的 `.monitor-state/<配置文件名>.json`，控制台配置默认在 `.dashboard/jobs/`。状态包含需求原文、续跑指令、Git 基线和[逐轮共享记忆](context-management.md)，请勿公开。建议按行列出验收条件。后续 agy 调用会将最近三轮压缩报告及部分变更路径作为进程参数传入。需求或基线失配时先核对原现场，保存改动后用新配置开始。重复运行同一配置可恢复进度。工作区锁仅约束同机使用相同临时目录和目标路径的 monitor.py run 与工作台任务，不能阻止外部编辑器或桌面客户端写入。执行期间不要切分支、提交或另开写入会话。

若提示 Antigravity 派发结果未确认，先停止监测，确认 agy 和其子进程均已退出，核对 git status 和 git diff。确认后用同一 Python 运行下列命令，控制台任务请替换成对应的 .dashboard/jobs/<ID>.local.json。然后重启原任务，本次交接不会再次发送给 Google。

```bash
python monitor.py recover-relay job.local.json --confirmed-stopped
```

若 HEAD 已改变，先人工检查提交与现场。不要通过删除状态或重置已有工作来重试。可在新 worktree 里新建任务。

## 验证

运行 `python -m unittest discover -s tests` 与 `npm --prefix web run build`。平台工作流在 macOS 和 Windows 执行上述检查。测试使用临时 Git 仓库和模拟的客户端响应，不消耗订阅。真实联调请用无敏感数据的测试仓库，在自然耗尽时观察接力、审核和完成事件。
