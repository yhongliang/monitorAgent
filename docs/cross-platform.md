# macOS 与 Windows 换机开发

## 同步开发分支

以下命令适用于远端已有该分支时的全新目录。先确认 GitHub 账户有仓库访问权。

```sh
git clone --branch feature/antigravity-relay https://github.com/yhongliang/monitorAgent.git
cd monitorAgent
git status -sb
git log -2 --oneline
```

已有克隆先检查 git status，保存本地修改，再运行以下命令。首次切换时 Git 可从唯一同名远端分支建立跟踪。

```sh
git fetch origin
git switch feature/antigravity-relay
git pull --ff-only origin feature/antigravity-relay
```

若提示分叉，比较 git log --left-right --oneline HEAD...origin/feature/antigravity-relay，先审查双方提交，不强推。离开设备前停止该目录的写入任务，检查 git diff、git status 和暂存差异，更新 [进度](progress.md)，提交后执行 git push -u origin feature/antigravity-relay。另一台设备拉取并核对提交号再开始工作。

## 每台设备独立准备

| 项目 | macOS | Windows PowerShell |
| --- | --- | --- |
| 建议环境 | Python 3.13、Node 22.12+、Git | 同左，建议 Windows 11 |
| 创建环境 | python3 -m venv .venv | py -3.13 -m venv .venv |
| 解释器 | .venv/bin/python | .\.venv\Scripts\python.exe |
| 前端 | npm | npm.cmd |
| agy | PATH 或 MONITOR_AGY 绝对路径 | 原生 agy.exe，检查沙箱可用性 |

按 [安装步骤](relay.md#准备) 重建依赖并分别登录。Windows 的 JSON 路径建议使用正斜杠。检查大小写、带空格的中文目录和 UTF-8 输出。工作流使用 PYTHONUTF8=1。

Git 同步代码和经过复核的文档。不要同步虚拟环境、node_modules、.dashboard、.monitor-state、凭证和本机绝对路径。工作区锁不跨设备。切换设备不迁移正在执行的线程，旧设备未退出前不要在新设备重复派发。

## 耐久验证

### 离线复现

从仓库根目录运行。测试只使用临时目录、模拟客户端、SQLite 和进程内模拟时间。无需启动控制台、真实订阅、修改系统时间或断开主机网络。现有双平台工作流的全量发现命令也会执行这些测试。

| 平台 | 专项命令 |
| --- | --- |
| macOS | `.venv/bin/python -m unittest discover -s tests -p test_endurance.py -v` |
| Windows PowerShell | `.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_endurance.py -v` |

在 macOS 可给专项命令加前缀 `PYTHONTZPATH="" PYTHONUTF8=1`，让 zoneinfo 只使用依赖中的 tzdata，复查没有系统时区库时的排期。该检查不覆盖 Windows 进程、文件锁和睡眠行为。

- 24 小时模拟以 15 分钟为最长复查间隔，每三小时注入一次短暂断线，共七次。确认恢复期间只等待，额度真正可用后才派发一次。另测连续离线、响应丢失和重启后的派发保护。
- 48 小时模拟从上海时间 12 月 31 日 22 时开始，每五分钟检查队列。首夜跳过开窗和一次预约，次日 00:30 唤醒，01:00 重开数据库并执行恢复。第二夜跳过关窗。另用纽约时区核对夏令时切换时 23:00 至 07:00 的实际 7 小时和 9 小时窗口。

### 实机长跑验收

获得启动和故障演练授权后，在 macOS、Windows 各选独立测试机与数据目录，使用同一代码提交，各连续观察至少 24 小时。记录起止时间、时区、系统和客户端版本、任务编号、事件时间、实际派发次数及脱敏异常。模拟时间和普通 CI 运行不能计入实机时长。

| 场景 | 操作与验收 |
| --- | --- |
| 跨午夜 | 设置当地 23:00 至 07:00 每日任务，22:00 前开始观察。核对午夜不重复领取，07:00 后无新派发。 |
| 睡眠唤醒 | 安排一次短预约，在其开始前睡眠，结束后唤醒。检查预约转待处理，每日任务按当前窗口处理。另核对手动暂停跨窗后仍暂停。 |
| 断网 | 在独立环境中于派发前短时断网再恢复。核对重连间隔、首次有效额度回读和派发顺序，不能因连接异常触发接力。 |
| 重启 | 在确认额度等待时重启监测服务。核对同一任务重新读取额度。遇到未确认派发，保留现场并核查，禁止为取证重发。 |
| 结束 | 按任务比对工作台时间线、检查点及客户端记录。发现重复、越窗派发或不明结果自动重发即停止，留存脱敏证据。未实际观察的场景单列待验。 |

双客户端补验按[测试矩阵](testing.md#上线前验收矩阵)执行。禁止在有业务任务运行的设备上主动中断网络或进程。
