"""Pair the three A60 waves in their registered order using the sealed request and score files."""

import argparse
from collections import Counter, defaultdict
import csv
from pathlib import Path
import json
from statistics import median

from posttraining.sft.v2.data import digest, require
from runtime.executor import read_json, save_json
from runtime.parallel import terminal_http_jobs


def cause(formal, row, job, requests, terminal):
    errors = {r["stop_reason"] for r in requests if r["status"] == 422}
    output = str((job.get("result") or {}).get("output") or "")
    if formal["pass"]:
        return "PASS"
    if "generation_truncated" in errors:
        return "TRUNCATED_422"
    if "Call IDs must be globally unique across history" in str([output, job.get("error"), row["agent_error"]]):
        return "CALL_ID_COLLISION"
    if "tool_arguments" in errors:
        return "TOOL_ARGS_422"
    if formal["timeout"] or "task_deadline" in errors:
        return "TIMEOUT"
    if errors:
        return "+".join(sorted(errors)) + "_422"
    if job["job_id"] in terminal or row["agent_error"] or output.startswith("Error executing command:"):
        return "OTHER_ERROR"
    return "CLEAN_FAIL"


def collect(wave):
    result = read_json(wave / "result.json")
    rows, rates = {}, []
    tokens, seconds = 0, 0.0
    for sid, seal in result["seals"].items():
        lane = wave / sid
        folder = lane / "attempt"
        require(digest(folder / "complete.json") == seal["scene"] and digest(lane / "requests.jsonl") == seal["requests"],
                "Scene or request seal differs")
        files = read_json(folder / "complete.json")["files"]
        def checked(name):
            require(digest(folder / name) == files[name], f"Score artifact changed: {name}")
            return read_json(folder / name)
        logs = defaultdict(list)
        with (lane / "requests.jsonl").open() as stream:
            for req in map(json.loads, stream):
                logs[req["task_id"]].append(req)
                dt = req.get("timing", {}).get("decode_seconds")
                if dt:
                    n = req["completion_tokens"] - 1
                    rates.append(n / dt)
                    tokens += n
                    seconds += dt
        terminal = terminal_http_jobs(folder)
        formal = [r for r in result["rows"] if r["scene"] == sid]
        for row, score in zip(checked("results.json"), formal, strict=True):
            task = row["task_id"]
            require(task == score["task"], "Score order differs")
            rows[sid, task] = dict(formal=int(score["pass"]), sim=int(row["task_pass"]),
                                   checks=sum(x["result"] for x in row["leaves"]), leaves=len(row["leaves"]),
                                   timeout=score["timeout"], cause=cause(score, row, checked(task + ".job.json"),
                                                                        logs[task], terminal))
    require(len(rows) == 60 and sum(x["leaves"] for x in rows.values()) == 485, "Incomplete A60 denominator")
    summary = {k: sum(x[k] for x in rows.values()) for k in ("formal", "sim", "checks", "leaves", "timeout")}
    summary.update(tasks=len(rows), sim_pass_formal_fail=sum(x["sim"] and not x["formal"] for x in rows.values()),
                   causes=dict(Counter(x["cause"] for x in rows.values())), decode_p50=median(rates),
                   decode_effective=tokens / seconds, latency_seconds=result["latency_seconds"],
                   elapsed_seconds=result["elapsed_seconds"], result_sha256=digest(wave / "result.json"))
    return summary, rows


def report(output, unmerged, p0b):
    waves = {"p0b": p0b / "validation/epoch-2/wave-3",
             "unmerged": unmerged / "validation/epoch-3/wave-3",
             "merged": output / "validation/epoch-3/wave-3"}
    arms, pairs = {}, {}
    for name, wave in waves.items():
        arms[name], pairs[name] = collect(wave)
    order = list(pairs["unmerged"])
    require(all(list(r) == order for r in pairs.values()), "Paired A60 order differs")
    table = []
    for sid, task in order:
        row = dict(scene=sid, task=task)
        for name, data in pairs.items():
            row.update({name + "_" + k: v for k, v in data[sid, task].items()})
        table.append(row)
    with (output / "task-pairs.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, table[0])
        writer.writeheader()
        writer.writerows(table)
    changes = {}
    for ref in ("p0b", "unmerged"):
        counts = Counter((row[ref + "_formal"], row["merged_formal"]) for row in table)
        changes[ref + "_to_merged"] = dict(both_pass=counts[1, 1], gained=counts[0, 1],
                                            regressed=counts[1, 0], both_fail=counts[0, 0])
    save_json(output / "r0-comparison.json", {"arms": arms, "paired": changes,
                                               "pairs_sha256": digest(output / "task-pairs.csv")})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "unmerged", "p0b"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    report(args.output, args.unmerged, args.p0b)
