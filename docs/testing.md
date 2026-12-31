# 测试与验收

按 [环境准备](relay.md#准备) 安装依赖后，在仓库根目录执行。测试使用模拟客户端和临时仓库。

| 检查 | macOS | Windows PowerShell |
| --- | --- | --- |
| 后端全量 | .venv/bin/python -m unittest discover -s tests | .\.venv\Scripts\python.exe -m unittest discover -s tests |
| 接力专项 | .venv/bin/python -m unittest discover -s tests -p test_relay.py | .\.venv\Scripts\python.exe -m unittest discover -s tests -p test_relay.py |
| 前端 | npm --prefix web run build | npm.cmd --prefix web run build |

[平台工作流](../.github/workflows/platforms.yml) 对两种系统执行全量测试和前端构建。配置存在不等于两平台已通过。

## 上线前验收矩阵

| 场景 | 预期证据 |
| --- | --- |
| 开关关闭、额度未知、手动中断 | 无 relay_started，原任务行为保持 |
| 首次无额度、已有回合耗尽 | 两种路径分别验证，每个标记最多一次 relay_started |
| agy 缺失、退出非零、无效 JSON | 分别记录不可用或失败，保留变更，不误报完成 |
| 重启、超时、两个任务争用同目录 | 未确认派发停止，第二个写入者被阻止 |
| 额度恢复但周窗口仍满 | 等待复查，不启动 Codex |
| 审核回合不匹配或无验收标记 | 转人工，不能置 finished |
| 正常完成 | 检查最终差异、测试结果和审核回合 ID |
| 中文路径、睡眠唤醒、跨午夜排期 | 两平台分别验证，无重复派发 |

真实联调使用可丢弃且无敏感数据的 Git 仓库，先提交一个小型测试用例，要求修复并运行测试。自然遇到额度耗尽时记录事件顺序，核对 agy 退出后才出现 relay_review。异常演练优先使用模拟进程。记录日期、平台、提交号、客户端版本、预期、实际结果和脱敏证据。未验证项保留待办。

## 本地验证记录

2026-12-31，macOS，代码提交 e8f1371。全量 70 项测试和前端生产构建通过。新增测试位于 tests/test_relay.py。

- 真实 Python 子进程在含空格的中文路径写入部分文件并以 9 退出。重载检查点后未重复启动，模拟 Codex 收到审核任务。
- 交接期间修改临时仓库 HEAD 后，保留未确认标记并阻止自动重发。
- 模拟审核回合被替换、旧状态缺少身份、进度消息含验收标记，均未误报完成。模拟再次耗尽后只接收新审核回合结果。
- 以上未调用真实 agy 或消耗模型额度。远端 9f0b1f2 未查到 push 工作流运行记录，Windows 结果未知。真实 CLI 和双订阅流程仍待验证。

## V0.4 验收记录

2026-12-31，macOS，代码提交 0faad56。80 项 Python 测试通过，前端类型检查与生产构建通过。覆盖控制台预算持久化、无效字段、缺失额度、跨午夜复查、无改动计数、超时计次、重启、到期后完成已有审核以及接力用尽后交还 Codex。

待实测时用空白测试仓库设置 max_relays 为 1、task_minutes 为 60，观察首次接力及重启后的去重。在总时限内复核第二次中断只记录 relay_skipped。另建只读任务将 max_stalled_relays 设为 1，确认连续无改动事件。当前 check-agy 未在开发环境发现 CLI，模拟参数检查不能替代真实调用。

## V0.5 验收记录

2026-12-31，macOS，基于 78e8aa8 的工作区版本。python3 -m unittest discover -s tests 通过 85 项，npm --prefix web run build 类型检查及生产构建通过。覆盖中文空格路径、CRLF 与重复验收行、多轮重启、长日志、未知字段、旧报告、需求失配、异常恢复和最终审核。模拟 Windows 参数转义与 UTF-16 长度限制，保留完整原文。

python3 monitor.py check-agy 未找到独立 CLI。待在两平台使用独立测试仓库核对真实报告格式、沙箱和连续接力。对照 memory.source.prompt 逐行检查两端提示及最终审核记录，确认长日志不会覆盖验收项。Windows 实机结果待记录。

## V0.6 验收记录

2026-12-31，macOS，提交 3aead1c。python3 -m unittest discover -s tests 通过 92 项，npm --prefix web run build 通过。覆盖配置往返、阈值、无效额度、提前分流与复核、客户端缺失回退、审核等待、事件去重、接力状态和重启核对。python3 compare_routes.py 输出[同组离线对照](optimization.md#v06-离线对照)。两种策略共用九个样例，均未调用真实客户端。

待在 Windows 和 macOS 实测表单与事件时间线。确认关闭时不提前派发，文档和测试首次低额度时只派发一次，审核任务等待恢复，仅在复核通过后完成。真实 agy 自检、沙箱及订阅验收仍待补齐。

## V0.7 验收记录

2026-12-31，macOS，提交 6afbd7f。python3 -m unittest discover -s tests 与快进同步后的 .venv/bin/python -m unittest discover -s tests 各通过 102 项，npm --prefix web run build 在两份工作区均通过。batch.example.json 通过配置校验，首批可执行项为 install 和 test。

tests/test_batch.py 使用临时 Git 仓库、并发屏障和模拟客户端。验证中文空格路径、独立分支并发、前向引用和依赖汇合、重复运行拒绝、非法依赖、工作区锁、HEAD 漂移、越界变更、验收和集成复测失败。真实 Git 冲突保留未合并索引、MERGE_HEAD 和双方分支，后继未派发，原仓库 HEAD 不变。

未运行真实订阅批次。check-agy 未找到独立 CLI，Windows 工作流暂无可核对结果。按[并行手册](parallel.md)复验时记录 Git 版本、分支、任务启动顺序、冲突现场和人工处置结果。

## V0.8 验收记录

2026-12-31，macOS，feature/antigravity-relay，代码提交 4405a46。Python 3.13.5 执行 `.venv/bin/python -m unittest discover -s tests` 全量 110 项通过。Node.js 22.22.2 执行 `npm --prefix web run build`，vue-tsc 类型检查和 Vite 生产构建通过。

- 临时 SQLite 与模拟客户端验证重复领取、同一回合多次状态上报、重启与未结束记录、时钟回退、等待区间合并和接力审核。三次领取样例得到成功、失败、待核对各一次，累计 19 秒，估算等待 6 秒。
- 验证接口按任务 ID 和事件编号追溯，过滤提示词、账户、回合 ID 和消息原文。历史记录缺少报告或审核字段时保留未知。损坏批次文件不影响其他记录，统计接口返回 503 后仍能领取任务。
- 临时 Git 仓库验证并行集成与冲突。冲突样例两项执行、一项集成、一项冲突转人工、一项未启动阻塞。模拟统计目录不可写时批次仍成功完成。
- 用 Vue 自定义渲染器和模拟接口独立检查面板。三次执行中两次成功显示 66.7%，按失败率筛选后只显示关联任务，刷新失败保留快照，空快照显示空状态。未启动项目，桌面和窄屏浏览器布局待验。
- `.venv/bin/python monitor.py check-agy` 和 `python3 monitor.py check-agy` 均未发现独立 CLI。未验证真实订阅、沙箱、双客户端或 Windows 实机。下一步在两平台使用同一数据目录核对批次退出后的统计、任务时间线和检查点，再开展长跑验证。

## V0.9 验收记录

2026-12-31，macOS，feature/antigravity-relay，代码提交 fff6175。Python 3.13.5 执行 `.venv/bin/python -m unittest discover -s tests` 全量 121 项通过。按[离线复现](cross-platform.md#离线复现)运行 11 项专项，默认环境及 `PYTHONTZPATH="" PYTHONUTF8=1`（tzdata 2026.6）均通过。默认 Node 10 版本过低，内置 Node 24 加载 Rollup 受 macOS 签名限制，临时选用已安装的独立 Node 22.22.2 后 `npm --prefix web run build` 类型检查和生产构建通过。

| 模拟场景 | 观察结果 |
| --- | --- |
| 24 小时额度等待 | 修复前第六次独立断线导致退出。修复后七次间歇断线均从 5 秒开始退避，额度可用后仅发送一个回合。持续断网按 5、10、20、40、60 秒重试后退出，未触发接力。 |
| 48 小时跨年排期 | 两个每日窗口共领取三次，含一次重启恢复，两次关窗。一次短预约错过后转待处理。手动暂停跨窗未重新入队。纽约夏令时切换两夜分别为 7 和 9 小时。 |
| 唤醒与额度复查 | 核验文档期间到达窗口终点，未创建线程。重启丢弃旧可用判断，重新读取到周额度已满，跨窗唤醒后保留下一排期。 |
| 派发不确定 | 发送后回执丢失，重新打开数据库和再次读取检查点均未重发。空派发标记和接力检查点缺失时转待核对。 |

本次未启动项目、未改变主机时间和网络。使用临时目录与模拟客户端，未执行操作系统睡眠、真实断网或整机重启。独立 agy 自检未通过，未验证真实订阅。Windows 实机、双平台各 24 小时长跑仍待按[验收步骤](cross-platform.md#实机长跑验收)记录。

## V1.0 验收记录

2026-12-31，feature/antigravity-relay，候选代码 dfd845a，旧版基线 4def723。macOS 15.8.4 x86_64，Python 3.13.5，SQLite 3.50.2，Git 2.39.3。项目默认 PATH 中的 Node 10 过旧，本次仅对构建进程选用已安装的独立 Node 22.22.2 和 npm 10.9.7。

| 命令 | 结果 |
| --- | --- |
| `.venv/bin/python -m unittest discover -s tests -p test_backup.py -v` | 10 项通过，已包含在全量结果中 |
| `.venv/bin/python -m unittest discover -s tests` | 全量 131 项通过 |
| `.venv/bin/python tests/release_drill.py -v` | 独立跨版本演练 1 项通过，需本地具备旧版提交 |
| `npm --prefix web run build` | vue-tsc 类型检查和 Vite 生产构建通过 |

- 临时 SQLite 覆盖已提交但尚在 WAL 中的数据、任务和事件、计划草稿、额度、会话守护、配置、批次统计和派发检查点。还原后重启恢复判定保留待核对状态，未重复领取。
- 服务锁占用、嵌套或已有目标、链接、清单越界键、文件损坏、外键失效、表列不兼容、复制期间外部写入与模拟磁盘空间不足均未生成有效目标。
- 旧版存储代码建库，候选版通过真实命令创建、校验和还原快照。候选副本从一项任务增加到两项，第二次还原后旧版读回一项任务，任务记录、事件及未确认派发检查点与原始数据一致。候选副本仍有两项，原备份再次校验通过。
- 未启动项目或使用本机任务。独立 agy 自检仍未发现 CLI。Windows 实机演练、真实客户端、浏览器交互及 V0.9 双平台各 24 小时长跑待补。本次没有验证旧代码直接读取新版写入数据。操作步骤和限制见[发布手册](release.md)。
