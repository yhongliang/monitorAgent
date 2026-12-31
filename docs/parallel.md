# 并行批次与冲突处理

V0.7 从 CLI 显式启动批次。原有工作台计划、单任务 run、已有会话和 Goal 沿用原调度。一个批次只操作一个仓库的新分支，保留原分支和工作目录。默认两个执行位，多个客户端会共享账号额度，额度查询不预留余额。

## 准备与运行

按[安装说明](relay.md#准备)准备 Python、依赖、Git 和客户端。目标是有提交、状态干净的 Git 仓库根目录。请配置本机 Git 作者和提交者，确认父目录可写，Windows 建议使用较短的本地路径。新 worktree 只检出 Git 跟踪内容，不复制本机依赖、密钥或未跟踪文件。批次配置放在目标仓库外。

复制 [batch.example.json](../batch.example.json) 为 batch.local.json，修改 cwd（相对配置文件或绝对路径）。示例的安装说明和测试说明可并行，文档索引等待两者集成。示例检查只验证文件和链接，实际使用请换成与任务匹配的验收命令。

| 平台 | 在本项目根目录运行 |
| --- | --- |
| macOS | `.venv/bin/python monitor.py batch batch.local.json --allow-local-commits` |
| Windows PowerShell | `.\.venv\Scripts\python.exe monitor.py batch batch.local.json --allow-local-commits` |

该参数授权调度器在新建的本地任务分支及集成分支提交，不会推送或合回原分支。只运行自己审查过的仓库和配置。检查命令直接在本机执行，Git 钩子、依赖、文件系统及账号可能共享，worktree 不提供安全沙箱。执行期间不要切换分支、改动工作区或另开写入者。

## 配置和调度

- id 为本仓库唯一批次名，使用小写字母、数字、短横线和下划线，开头为字母或数字，最多 32 位。workers 为 1 至 8，设为 1 可串行。tasks 为 1 至 30 个新任务。
- 各任务包含 id、title、requirement、acceptance、files 和 checks。depends_on 引用同批任务 ID，允许前向引用。重名、缺失、自依赖、重复依赖和环在创建 worktree 前拒绝。
- files 列出允许提交的具体相对文件名，使用正斜杠，改名要列出新旧路径。清单限制提交范围，无法阻止进程写文件。越界修改会留在任务目录等待人工核对。
- checks 至少一组参数数组，每组最多运行 180 秒。python 指当前解释器，Windows 其他程序需使用可直接执行的 exe。检查应可重复且不改动 Git 状态。max_resumes 默认 0，接力默认关闭。可按项设置 antigravity 与 [routing_type](quota-strategy.md#按任务类型分配)。
- 无依赖项从原始 HEAD 建独立分支，有依赖项从依赖全部集成后的当前集成分支建立，可能包含已经集成的其他工作。每项复用原任务执行器与检查点。任务运行期间 HEAD 固定。完成且检查通过后调度器才提交，未改动则跳过提交。
- 单个集成者依次合并任务提交，每次重跑所有已集成任务及当前项的检查。复测通过才释放下游任务。所有检查通过后退出码为 0，请人工审阅集成分支再决定是否合回原分支。

## 保留现场与人工复核

批次在目标仓库同级创建 `.<仓库名>-batch-<id>`。batch.json 记录依赖、状态、基线、工作目录、分支与已知提交。t1、t2 等对应配置顺序，integration 为集成工作区。本机配置和 .monitor-state 含原始要求及会话信息，请勿公开。成功和失败均保留现场。

冲突、验收失败、HEAD 漂移或执行结果不明确时，停止释放新任务，通知其他执行器停止后续派发。已经运行的回合可能继续到安全停止点。失败状态为 manual，未启动项为 blocked。进程强制退出可能只留下 running 或 integrating，按结果不明处理。相同批次目录或分支存在时拒绝重发。

1. 确认进程退出，核对 batch.json、各任务检查点和 `git worktree list`。遇到 agy 结果未确认，先按[接力恢复说明](relay.md#状态与恢复)核对。
2. 在 integration 中运行 `git status`、`git diff --name-only --diff-filter=U`、`git log --oneline --graph -12`。冲突时保留合并索引和 MERGE_HEAD，不自动选择任一版本。
3. 在原现场人工解决冲突并复测。如需继续，先人工完成集成、确认新基线，再使用新批次 ID 及 workers 为 1 的配置只执行剩余任务。当前不自动续跑中断的批次，不删除分支或工作区。
