# 开发交接 · 2026-12-31

开发分支 feature/antigravity-relay，起点 a3064fb。[V1.0 发布准备](release.md) 已完成离线演练，尚未正式发布。V0.9 双平台各 24 小时实机长跑和真实客户端联调待补。先核对本地分支和最新提交，避免把历史记录当作新设备的验证结果。

换设备或开启新会话时，可直接复制 [新会话续开发提示词](../README.md#新会话续开发提示词)。

## 已完成

- 2026-12-31，feature/antigravity-relay，基于 4def723，代码提交 dfd845a。新增工作台离线备份、校验和还原工具，整理[兼容矩阵和已知问题](release.md)。macOS Python 3.13.5 执行 `.venv/bin/python -m unittest discover -s tests` 通过 131 项，`.venv/bin/python tests/release_drill.py -v` 独立跨版本演练通过，Node 22.22.2 执行 `npm --prefix web run build` 通过。使用临时数据，未启动项目或操作本机运行数据。见[V1.0 验收记录](testing.md#v10-验收记录)。

- 2026-12-31，feature/antigravity-relay，基于 e36f4d2，代码提交 fff6175。修复断线累计、创建会话前跨窗和检查点不明时自动恢复的问题。macOS Python 3.13.5 执行 `.venv/bin/python -m unittest discover -s tests` 通过 121 项。11 项耐久专项在系统时区库和仅 tzdata 环境均通过。使用独立 Node 22.22.2 执行 `npm --prefix web run build` 通过。未启动项目，未找到独立 agy。详见[V0.9 验收记录](testing.md#v09-验收记录)。

- 2026-12-31，feature/antigravity-relay，基于交接提交 cc7fe80，代码提交 4405a46。在正式开发目录完成[统计与分析面板](operations.md#统计与分析)及批次事件采集。macOS Python 3.13.5 执行 `.venv/bin/python -m unittest discover -s tests` 通过 110 项，`npm --prefix web run build` 通过。独立组件模拟渲染通过，未启动工作台。详见[V0.8 验收记录](testing.md#v08-验收记录)。当前环境未找到独立 agy，真实双客户端及 Windows 验收待补。

- 2026-12-31，feature/antigravity-relay，代码提交 6afbd7f。新增 [CLI 并行批次](parallel.md)，支持独立工作树、依赖检查、限并发、串行集成与冲突转人工。工作台原有计划仍串行。macOS 上 Python 3.11 与另一份快进同步的 Python 3.13 环境分别执行全量测试，均通过 102 项，两处 npm --prefix web run build 均通过。详见[验收记录](testing.md#v07-验收记录)。check-agy 未找到独立 CLI，真实客户端和 Windows 验收仍待补齐。

- 2026-12-31，feature/antigravity-relay，V0.5 提交 f8926b2，V0.6 提交 3aead1c。实现[按任务类型与额度分配](quota-strategy.md#按任务类型分配)，默认关闭。macOS 执行 python3 -m unittest discover -s tests 通过 92 项，npm --prefix web run build 通过。python3 compare_routes.py 对照同组 9 个样例，3 项决策改变，见[离线对照](optimization.md#v06-离线对照)。python3 monitor.py check-agy 仍未发现 CLI。未验证真实质量、耗时及 Windows 实机行为。

- 2026-12-31，feature/antigravity-relay，已核对 HEAD 为 78e8aa8。基于该提交的 V0.5 工作区改动已实现[逐轮共享记忆和上下文压缩](context-management.md)。macOS 上 python3 -m unittest discover -s tests 通过 85 项，npm --prefix web run build 通过。Windows 参数长度仅做模拟验证。
- 本次 python3 monitor.py check-agy 未找到独立 CLI。可见 Antigravity 桌面应用，当前 PATH、常用安装目录和可访问的用户目录中均未定位到 agy。未验证登录、沙箱或真实额度。

- 2026-12-31，代码提交 0faad56。V0.4 增加三项可选预算、动态等待、CLI 自检及控制台设置。macOS 上 python3 -m unittest discover -s tests 通过 80 项，npm --prefix web run build 通过。

- 接力开关、额度判定、串行派发、同一中断去重、审核标记和人工恢复已实现。
- 本地 macOS 验证 e8f1371，执行 python3 -m unittest discover -s tests 共 70 项通过，npm --prefix web run build 通过。模拟客户端覆盖重启、异常退出、HEAD 漂移、错误回合和再次耗尽。详见 [验收记录](testing.md#本地验证记录)。
- 已配置 macOS 与 Windows 工作流。架构、实施、协议和换机说明已补齐。

## 下一位开发者

1. 在两平台核对 [自动化检查](testing.md) 结果，记录运行链接及失败用例。Windows 实机尚未验证。
2. 在已启用 agy 的终端运行 python monitor.py check-agy，并检查实际沙箱。应用内 Codex 已确认 ChatGPT 登录，App Server 启动受限，额度读取未通过。需确认独立 CLI 的绝对路径并在调度器环境设置 MONITOR_AGY。
3. 用独立测试仓库记录首次无额度、中途耗尽、恢复审核及异常退出的证据。真实订阅联调尚未完成。
4. 补验预算上限、连续交接和重启后逐行核对验收项，随后用相同仓库和验收条件实测 V0.6 的首轮通过率、返工次数和耗时。
5. 用独立仓库复验 V0.7 批次与人工冲突处理。当前没有跨设备锁或运行中线程迁移。核对 V0.8 的批次任务、事件和状态与 batch.json 一致。
6. 获得启动授权后，在桌面与窄屏浏览器核对指标筛选、时间线和统计异常提示。按[实机长跑验收](cross-platform.md#实机长跑验收)在 macOS 和 Windows 分别记录至少 24 小时的运行证据。
7. 在 Windows 完整克隆运行[独立升级回退演练](release.md#可复现演练)，补验锁、路径和权限。在两平台核对真实客户端及切换前后的任务与事件，汇总未解决问题后再决定是否发布。

## 交班记录格式

每次追加日期、开发分支、验证的代码提交、实际运行命令及结果、未完成验收项和明确下一步。仅记录脱敏信息。换机操作见 [跨平台说明](cross-platform.md)。
