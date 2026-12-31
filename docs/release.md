# V1.0 稳定发布准备

**状态为候选版本，尚未正式发布。** 已完成从 V0.9 提交 `4def723` 到当前代码的离线升级与回退演练。工作台沿用原 SQLite 表和检查点格式，本阶段没有原地迁移。发布前仍需补齐双平台实机证据。具体命令及结果见[验收记录](testing.md#v10-验收记录)。

## 兼容矩阵

| 范围 | 目标条件 | 已验证与待验证 |
| --- | --- | --- |
| macOS | 本机工作台、CLI、Git worktree | macOS 15.8.4、x86_64、Git 2.39.3 完成离线测试与构建。Apple Silicon、实机长跑待验 |
| Windows | 建议 Windows 11、原生 Git、PowerShell、UTF-8、短本地路径 | 已提供平台工作流和离线命令。文件锁、重解析点、命名管道、真实睡眠唤醒及长跑待实机确认 |
| Python / SQLite | 工作台及备份使用 Python 3.11+，按 requirements.txt 安装依赖。原单任务 CLI 最低 3.10 | 本次使用 Python 3.13.5、SQLite 3.50.2。其他组合未在本阶段复验 |
| 前端 | 项目声明 Node.js ^22.12.0 或 >=24.0.0，使用 npm 和锁文件 | 独立 Node 22.22.2、npm 10.9.7、Vite 7.3.8 生产构建通过。浏览器交互待验 |
| 客户端 | 两平台均支持本地 stdio 方案。共享 Unix socket 限支持的平台。接力还需独立 agy 或 agy.exe 及沙箱 | 客户端调用使用模拟数据。登录、额度、真实交接和桌面协议兼容性待验 |
| 数据 | 同机同路径优先。格式 1 工作台备份，SQLite 核心表列与当前代码一致 | 已验证 `4def723` 建库、新版读取与写入、旧版读取升级前备份。其他版本、跨设备迁移、新版写入后的降级兼容性未验证 |

## 停机备份与还原

在控制台数据目录以外选择仅操作者可访问的本地存储，预留备份、演练及回退副本的空间。**备份为明文，可能包含任务原文、交接内容、账户标识和 planner.local.json 中的密钥。** 使用受保护的存储，勿放进代码仓库或上传。SHA-256 用于检查文件是否变化，不能证明来源可信。仅还原自己保管的备份。

1. 记录旧代码的 `git rev-parse HEAD`、运行环境、前端产物版本、原数据目录、项目路径和任务状态。保留旧代码、依赖及构建产物。旧版没有备份命令，以下操作从候选代码目录执行。
2. 暂停排期和队列，停止会话守护，等待所有回合、接力和批次结束，退出服务。确认没有其他写入者。锁被占用时停止操作，不能移除锁文件绕过检查。
3. 执行下面对应平台的命令。示例从当前目录的 `.dashboard` 读取。自定义数据目录或独立候选目录请改成旧数据的绝对路径。每次使用全新的目标名，父目录须已存在。任一步返回非零即停止。

### macOS

```bash
.venv/bin/python -m dashboard.backup create .dashboard ../monitor-before-upgrade
.venv/bin/python -m dashboard.backup verify ../monitor-before-upgrade
.venv/bin/python -m dashboard.backup restore ../monitor-before-upgrade ../monitor-candidate
```

### Windows PowerShell

```powershell
.\.venv\Scripts\python.exe -m dashboard.backup create .dashboard ..\monitor-before-upgrade
.\.venv\Scripts\python.exe -m dashboard.backup verify ..\monitor-before-upgrade
.\.venv\Scripts\python.exe -m dashboard.backup restore ..\monitor-before-upgrade ..\monitor-candidate
```

三条命令均不启动服务。逐步比对输出中的文件数 files、任务数 jobs 和事件数 events。pending_jobs 包含排期、排队、监测及暂停中的任务，enabled_guards 为已启用的守护数。任一非零都意味着启动后可能自动执行。还原如实保留原状态，不能靠还原清除未确认派发。演练只用临时数据，不能直接把备份中的 data 目录作为运行目录。

### 备份边界

| 数据 | 处理方式 |
| --- | --- |
| 工作台数据库 | 使用 SQLite 备份接口合入已提交的 WAL 数据，保留任务、事件、计划、验收、账户快照和会话守护 |
| 数据目录中的普通文件 | 包含 jobs 配置与 .monitor-state 检查点、batches 统计和本机配置。跳过服务锁、任务锁及 SQLite 临时文件。不保留空目录、权限元数据和链接 |
| 独立 run | 另行停机备份配置文件和旁边的 `.monitor-state/<配置文件名>.json`，保持配置文件名、相对路径和原工作区。还原时成对核对，不重建丢失的派发状态 |
| 批次与项目 | 另行保留原仓库、分支、工作树、批次目录和项目内验收报告。统计文件无法重建批次。冲突按[并行手册](parallel.md)处理 |
| 客户端与凭证 | 本机线程、客户端登录、环境变量、第三方服务和外部项目文件不在工作台备份中。换机见[跨平台说明](cross-platform.md) |

## 升级与回退

1. 在独立目录准备候选代码与依赖，按[测试清单](testing.md)运行全量测试和生产构建，再执行下方跨版本演练。原代码和原数据保持可用。只对还原出的候选副本进行升级检查。
2. 对照任务 ID、排期、线程、派发标记、接力次数、计划依赖、事件和守护状态。确认项目路径、账户、线程和工作区基线一致。获准上线后只启动一个实例，显式指定 `--data-dir` 为候选副本。先核对状态，再按记录逐项恢复排期和守护。
3. 若发现启动异常、数据缺失、重复派发或检查点失配，停止候选版本并保留现场。若升级后发生过写入，先单独备份新版数据，核对这段时间的回合和文件改动。旧快照不含后续写入，未经核对直接切回可能重发任务。
4. 用候选版本的工具再次验证原备份并恢复到第三个新目录。macOS 执行 `.venv/bin/python -m dashboard.backup restore ../monitor-before-upgrade ../monitor-rollback`。Windows 执行 `.\.venv\Scripts\python.exe -m dashboard.backup restore ..\monitor-before-upgrade ..\monitor-rollback`。使用升级前记录的旧代码、依赖和前端产物配对该副本。重复第 2 步的核对，遇到派发不明转人工。
5. 留存两次提交号、备份时间、汇总数、校验结果和人工处置记录。禁止用旧代码直接操作已被新版写入的数据库。核验不通过时保留三份数据和原备份。

## 可复现演练

从完整 Git 克隆的项目根目录执行，需能读取 `4def723`。演练通过 Git 读取固定提交中的存储、模型和检查点代码，在临时目录内运行，不切换分支，不启动项目。常规备份测试会被全量测试自动发现。跨版本演练需单独执行，以免浅克隆环境缺少旧提交。

| 环境 | 命令 |
| --- | --- |
| macOS | `.venv/bin/python tests/release_drill.py -v` |
| Windows PowerShell | `.\.venv\Scripts\python.exe tests/release_drill.py -v` |

旧版写入一项待核对任务、事件和未确认派发标记。候选工具备份、校验并还原，候选代码读取原记录并新增第二项任务。再从同一备份独立还原，用旧版核对原任务、事件及检查点完全一致，同时确认候选副本保留两项任务。演练不覆盖真实客户端升级或生产环境切流。

## 已知问题与发布待办

- **V0.9 实机验收待补。** macOS 和 Windows 各需至少 24 小时运行记录，覆盖真实睡眠唤醒、断网、重启与跨午夜。按[耐久验证](cross-platform.md#耐久验证)采集证据。
- **客户端联调待补。** 当前环境未检测到独立 agy。接力默认关闭，需补两平台沙箱、双订阅和恢复审核验证。未确认派发按[恢复手册](relay.md#状态与恢复)处理。
- **数据只在本机协调。** 不提供跨设备锁、运行中线程迁移或中断批次自动续跑。备份校验不检查客户端在线状态、外部文件或每份业务 JSON 的语义。
- **文件系统限制。** 目录中存在符号链接、重解析点或特殊文件时停止。失败可能留下目标同级的 `.monitor-partial-*` 临时目录，按敏感数据保护，不能作为有效备份。目标重名时换用新路径。
- **工具链与界面。** Node 10 无法构建。某些内置 Node 受 macOS 签名限制无法加载 Rollup，使用独立受支持的 Node。桌面和窄屏统计面板仍待浏览器验收。任务级 Token、费用及实际返工次数缺少可靠来源。
- 正式发布前补齐上表未验收的平台证据、双平台工作流链接和恢复记录。交班见[进度页](progress.md)，未发布内容见[变更记录](../CHANGELOG.md)。
