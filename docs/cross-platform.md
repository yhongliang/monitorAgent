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
