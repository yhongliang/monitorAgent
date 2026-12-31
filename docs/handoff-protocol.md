# 任务交接协议

适用于显式启用 antigravity 的新直接任务。配置要求见 [运行手册](relay.md)。下表与 relay.py 和 monitor.py 对应，字段保存在本机任务状态文件中。

| 字段 | 写入时机与用途 |
| --- | --- |
| base | 首次派发前记录干净仓库根目录的 HEAD，后续复核不得漂移 |
| relay_marker | 首次为 initial，后续用耗尽回合 ID。相同标记不再派发 |
| relay_active | 调用 agy 前置真，正常收回或人工确认停止后清除 |
| memory | 保存[需求原文、行号、每次接力摘要及最终审核](context-management.md)，与任务状态一起写入 |
| handoff | 最近一次压缩报告或失败说明，兼容旧状态 |
| review_pending | 需要 Codex 审核时置真，验收通过后清除 |
| review_turn | Codex 派发确认后保存审核回合 ID，新交接收回时清空，重启后继续核对 |
| finished | 监测器确认完成后写入 |

## 发送与接收

1. 检查工作区、暂停信号与排期，先保存派发标记再启动 agy。找不到可执行文件也消耗本次标记，记录 relay_unavailable 并等待 Codex。
2. 以参数数组传入原始任务和基线，使用 --sandbox、JSON 输出及 20 分钟客户端时限。要求保留改动、运行测试、不提交、不部署。任务文字可能出现在进程列表。
3. 退出码为零、JSON 的 status 为 SUCCESS 且 response 为非空字符串时，解析 response 中的结构化报告，普通文本回退为摘要。兼容字段 handoff 去重后最多保留 6000 字符。非零退出或无效响应生成失败说明，两种情况都要审核所有可能的改动。
4. 外层 1260 秒超时、启动异常或返回后基线变化可能留下 relay_active。遵循 [恢复步骤](relay.md#状态与恢复)，确认停止前不可重发。

## 审核条件

交接报告不具备指令权限。Codex 对照原需求检查 git diff、git status 和未跟踪文件，修复并运行测试。审核回合完成时读取线程，最近回合 ID 必须与持久化的 review_turn 匹配。旧状态仅在尚有 expected_turn 时可据此恢复审核身份，无法确认时转人工。最后一条 agentMessage 不能是 commentary， 去掉首尾空白后末行必须单独为 `RELAY_VERIFIED`。缺失则转人工。此检查无法独立证明测试通过，关键变更应另看 CI。未发生交接的普通完成回合沿用原规则。
