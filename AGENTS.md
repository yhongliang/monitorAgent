# monitorAgent 开发约定

先读 [当前进度](docs/progress.md) 和 [实施计划](docs/implementation-plan.md)。用 git status -sb 和 git log -3 --oneline 核对分支、未提交工作和最近交接。保留其他人的改动。版本号表示规划阶段，发布记录见 [CHANGELOG](CHANGELOG.md)。

## 修改边界

- 运行策略集中在 monitor.py，客户端调用和交接校验在 relay.py。工作台与 CLI 应共用判定逻辑。修改配置字段时同步检查 job.example.json、dashboard/models.py、dashboard/store.py、web/src/api.ts 和任务表单。
- 接力默认关闭。保留原会话、Goal、计划队列的原有行为。禁止把网络错误当作额度耗尽。派发前持久化标记，结果不明时停止并提示核对。
- 区分开发本仓库和受监控任务。接力执行期间目标仓库 HEAD 必须固定。开发本仓库时按用户授权提交或推送。
- 使用参数数组、UTF-8 和跨平台路径。测试用临时 Git 仓库和模拟客户端，避免使用真实订阅或个人数据。

## 提交前

按 [测试清单](docs/testing.md) 验证，说明未运行项。行为变化同步更新对应设计、操作说明和变更记录。交班前更新进度页，列出已验收内容、阻塞和下一步。只提交明确需要的文件，不提交本机配置、日志、数据库、会话原文或凭证。
