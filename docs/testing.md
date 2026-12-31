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
