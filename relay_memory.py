"""Local, deterministic handoff summaries. Only the original prompt defines requirements."""
import json


def source(job, base):
    prompt = job["prompt"]
    return {"version": 1, "base": base, "prompt": prompt, "continuation": job["continuation"],
            "requirements": {f"R{i}": i for i, line in enumerate(prompt.splitlines(), 1) if line.strip()}}


def validate(job, data):
    if "memory" not in data:
        return
    memory = data["memory"]
    if (not isinstance(memory, dict) or memory.get("source") != source(job, data.get("base"))
            or not isinstance(memory.get("rounds"), list)
            or any(not isinstance(row, dict) for row in memory["rounds"])):
        raise ValueError("共享记忆与需求版本或基线不一致，请人工复核后新建任务")


def compact(text, limit):
    # Keep the last occurrence of repeated log lines and the tail of long reports.
    lines = dict.fromkeys(line.strip() for line in reversed(text.splitlines()) if line.strip())
    value = "\n".join(reversed(lines))
    if len(value) <= limit:
        return value
    half = (limit - 5) // 2
    return value[:half] + "\n...\n" + value[-half:]


def field(value):
    if isinstance(value, str):
        return compact(value, 400) or None
    return None


def claims(message, ok, requirements):
    try:
        obj = json.loads(message) if ok else None
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        obj = {}
    ids = obj.get("claimed_met")
    reported = {key for key in ids if isinstance(key, str)} if isinstance(ids, list) else set()
    claimed = [key for key in requirements if key in reported]
    tests = []
    if isinstance(obj.get("tests"), list):
        for test in obj["tests"]:
            if isinstance(test, dict) and (command := field(test.get("command"))):
                tests.append({"command": command, "result": field(test.get("result"))})
                if len(tests) == 8:
                    break
    return {"claimed_met": claimed, "tests": tests or None,
            "blockers": field(obj.get("blockers")), "next": field(obj.get("next")),
            "changes": field(obj.get("changes")) or compact(message, 800)}


def append(job, data, message, ok, paths):
    validate(job, data)
    origin = source(job, data["base"])
    rounds = data.get("memory", {}).get("rounds", [])
    row = {"round": data.get("relay_count"), "marker": data.get("relay_marker"),
           "report_ok": ok, "paths": paths, **claims(message, ok, origin["requirements"])}
    return {"source": origin, "rounds": [*rounds, row]}


def context(job, data):
    validate(job, data)
    rounds = data.get("memory", {}).get("rounds", [])
    if not rounds:
        return compact(data.get("handoff", ""), 2000)
    entries = []
    for row in reversed(rounds[-3:]):
        # Bound fields separately so a long test log cannot displace blockers or next steps.
        limit = 900 if entries else 2000
        fields = []
        for key, weight in (("round", 1), ("report_ok", 1), ("claimed_met", 2), ("blockers", 4),
                            ("next", 4), ("tests", 5), ("changes", 5), ("paths", 3)):
            value = json.dumps(row.get(key), ensure_ascii=False)
            fields.append(key + "=" + compact(value, (limit - 100) * weight // 25))
        entries.append(" ".join(fields))
    return "\n".join(entries)
