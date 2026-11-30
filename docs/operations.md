# 监测控制台操作手册

## 首次在本机运行

准备 Python 3.11+ 和 Node.js 22.12+，从项目根目录执行。macOS 和 Linux 可用以下命令。Windows 激活虚拟环境时使用 `.venv\Scripts\Activate.ps1`，Python 命令可按安装方式替换成 `py -3`。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
node --version
npm --prefix web ci --ignore-scripts
npm --prefix web run build
codex login
python -m dashboard
```

打开 [本机控制台](http://127.0.0.1:8765)。也可用 `python -m dashboard --port 8766 --data-dir /path/to/dashboard-data` 指定端口和持久目录。同一个数据目录只运行一个服务实例。

Codex CLI 不在 PATH 时，增加 `--codex /path/to/codex`。默认排期时区为 `Asia/Shanghai`，可按执行机所在地修改。

开始夜间监测前保持主机通电、联网与唤醒。关闭网页标签可继续值守。选择原会话任务时，使用 [现有 CLI 说明](../README.md) 中的共享 App Server 或已关闭会话的接管方式。

macOS 上可用 `caffeinate -i .venv/bin/python -m dashboard` 在运行期间防止空闲睡眠。操作系统睡眠或关机会暂停本机调度。

## 日常操作

1. 打开控制台，确认额度卡片有刷新时间和最新采集时间。
2. 新建任务，填写名称、本机绝对项目路径，选择输入新任务提示或已有线程 ID。
3. 选择手动、预约一次或每天的时间窗口。夜间窗口可选 23:00 到次日 07:00，时区按执行机所在地填写。
4. 保存后从任务列表选择任务。需要立刻值守时点「立即监测」；按排期值守时等待预约开始。
5. 在任务详情查看 Codex 的实际状态、等待原因、重置卡记录与最近事件。遇到审批或交互输入时打开实际 Codex 会话。
6. 暂停监测后查看「暂停中」或「已暂停」。暂停中的活动回合保留至该回合结束。再次启用排期或立即监测时会沿用持久化的线程。「立即监测」会按手动方式入队，适合主动提前启动。

### 查询 Codex 会话 ID

从项目根目录运行 `.venv/bin/python monitor.py threads`。在结果中按 `name` 和 `cwd` 找到目标，复制其 `id` 到「接管已有会话」的「Codex 会话 ID」。使用共享 App Server 时，给命令追加 `--socket /path/to/codex.sock`。通过控制台新建的会话在派发后，可从任务详情的「任务参数」读取会话 ID。

### 第三方模型

在启动服务的终端设置对应环境变量，再在任务表单填 HTTPS Chat Completions 地址、模型名和环境变量名。密钥管理由终端环境或系统服务负责。第三方输出作为事件摘要展示，其故障与 Codex 任务状态分别记录。

### 重置卡

自动兑换已关闭，额度卡片只显示可用卡数。任务等待自然刷新。旧版中未确认的兑换请求保留为待人工核对，请查看 Codex 账户用量记录。

## 值守、备份和恢复

- **停机前** · 先暂停正在监测的任务，等待当前回合结束并确认状态后退出本机服务。
- **备份** · 在服务退出后复制整个数据目录，并记录执行机上原项目和 Codex 会话的位置。备份文件需与项目代码分开管理。
- **恢复** · 将数据目录复制到目标设备，使用 `--data-dir` 启动。先核对路径、账户和会话历史。保留原 ID 的任务需要同一执行环境上的会话记录。
- **升级** · 备份数据后更新代码、安装依赖并重建网页，然后按相同数据目录启动。
- **换机** · 使用 `git clone https://github.com/yhongliang/monitorAgent.git` 下载代码，安装同样的依赖，登录自己的 Codex。运行记录需按备份恢复流程迁移。

## 常见问题

| 现象 | 检查 |
| --- | --- |
| 基础页面无法打开 | 确认执行了前端构建，终端服务正在运行，访问的端口一致 |
| Vite 报 Node 版本或原生模块签名错误 | 选择 [技术说明](architecture.md) 中支持的独立安装版 Node.js，再运行 `npm --prefix web ci --ignore-scripts` |
| 额度显示无法读取或过期 | 检查 Codex 登录、账户、网络和 CLI 版本，可在终端运行 `python monitor.py status` |
| 预约没有立即开工 | 查看启动时间、时区、允许窗口、队列、服务存活、主机唤醒与额度状态 |
| 重启后显示待核对 | 到原会话核对是否已有执行，再决定恢复排期或立即监测 |
| 仓库返回 Repository not found | 确认 GitHub 仓库地址匹配。访问私有仓库时，检查当前设备的授权 |
| 手机无法连接本机地址 | 当前阶段从运行服务的电脑使用，跨设备接入见 [服务器部署准备](architecture.md#服务器部署前需要提供的信息) |

## 验收命令

```bash
python -m unittest discover -s tests -v
npm --prefix web run build
```
