# 接力任务状态机

下图描述执行阶段，名称用于读图。实际判断结合回合状态、额度响应和 [持久化字段](handoff-protocol.md)，不新增数据库枚举。

```mermaid
stateDiagram-v2
    [*] --> Check
    Check --> Codex : 可执行
    Check --> Relay : 确认耗尽或首次低额度分流且允许接力
    Check --> Wait : 暂不可派发
    Codex --> Check : 额度中止
    Codex --> Done : 普通完成或审核通过
    Codex --> Manual : 验收缺失或异常中断
    Relay --> Check : 已收回或客户端缺失
    Relay --> Manual : 结果不明
    Wait --> Check : 到期复查
    Manual --> Wait : 确认进程退出并恢复交接
    Done --> [*]
```

| 观察到的信号 | 处理 |
| --- | --- |
| relay_started 后服务退出 | 保留现场，核查残留进程和 HEAD。仅未确认派发可用 recover-relay |
| relay_finished | 已收回进程结果，等待复查额度，不能据此宣布任务成功 |
| relay_review | Codex 正在复核，仍可能再次耗尽额度 |
| manual_check 或 resume_limit | 查原线程、验收输出和次数上限，不自动清零 |
| 暂停或排期结束 | 停止后续派发，已运行的 agy 可能仍在写入 |

例如回合 T1 耗尽后保存标记 T1。重启后再次观察到 T1 只等待。若审核回合 T2 也因额度失败，且预算允许，则有新的派发机会。状态不明、账号变化或 HEAD 改变时应先人工核对。
