"""Replay fixed, anonymous tasks against the baseline and opt-in policy without clients."""
from collections import Counter
import json
import sys

from monitor import route_agent


# Task, type, five-hour usage, weekly usage, service permission, first dispatch.
CASES = (
    ("更新安装说明", "docs", 90, 30, True, True),
    ("补充跨平台路径测试", "tests", 15, 96, True, True),
    ("修复排期计算", "development", 90, 30, True, True),
    ("核对变更与验收项", "review", 100, 40, False, True),
    ("恢复中断的开发任务", "development", 20, 100, False, False),
    ("继续中断的测试任务", "tests", 93, 50, True, False),
    ("校对使用示例", "docs", 89, 89, True, True),
    ("回归额度检查", "tests", None, 91, True, True),
    ("更新故障恢复步骤", "docs", 95, 50, False, True),
)


def compare():
    rows = []
    for task, kind, short, weekly, allowed, initial in CASES:
        quota = {"short": {"usedPercent": short}, "weekly": {"usedPercent": weekly}, "allowed": allowed}
        row = dict(task=task, routing_type=kind, short=short, weekly=weekly, allowed=allowed, initial=initial)
        for policy, routing in (("baseline", "off"), ("routed", kind)):
            agent, reason = route_agent({"antigravity": True, "routing_type": routing}, quota, initial=initial)
            row[policy] = {"agent": agent, "reason": reason}
        rows.append(row)
    totals = {key: Counter(row[key]["agent"] for row in rows) for key in ("baseline", "routed")}
    return {"counts": totals, "changed": sum(r["baseline"]["agent"] != r["routed"]["agent"] for r in rows),
            "tasks": rows}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(compare(), ensure_ascii=False, indent=2))
