"""Frozen single-task training snapshots and the seed-123 group schedule."""

from collections import Counter, defaultdict
import json
import random
import zipfile

from posttraining.sft.v2.data import digest, require, roles
from runtime import executor as rt
from runtime.student_validation import same_or_save

PRIMARY = (("0567e470", "d7626c44"), ("58fe4605", "d2e4db95"))
RESERVE = (("00c63e73", "7d85f556"), ("0f23ff1e", "e65fc86e"))


def train_scenes(archive, split):
    allowed = {r["source_file"]: r for r in split if r["role"] == "train"}
    require(len(allowed) == 51, "Expected 51 training scene members")
    for name, row in allowed.items():
        require(name.endswith(row["session_id"] + ".json") and "/" not in name, "Unexpected training member")
        scene = json.loads(archive.read(name))
        require(scene["id"] == row["session_id"], "Training member identity differs")
        yield row, scene


def build(pack):
    manifest = rt.read_json(pack / "manifest.json")
    require(digest(pack / "index.jsonl") == manifest["files"]["index.jsonl"]["sha256"]
            and digest(pack / "manifest.json") == "802d47b9acf55f51ca6296cf923774acc2de6f8431c4a0298588c24452f49c8c",
            "Expected the sealed clean-4096 teacher index")
    with (pack / "index.jsonl").open() as fp:
        teacher = {(r["session_id"], r["task_id"]) for r in map(json.loads, fp)}
    scenes, tasks, cumulative = {}, [], 0
    with zipfile.ZipFile(rt.ZIP) as archive:
        for row, scene in train_scenes(archive, roles()):
            sid = scene["id"]
            scenes[sid] = scene
            for k, t in enumerate(scene["tasks"]):
                if "/check/task_progress" in json.dumps(t["execution_check_apis"]):
                    cumulative += 1
                elif (sid, t["id"]) in teacher and t["difficulty"] in ("medium", "hard"):
                    tasks.append(dict(scene=sid, task=t["id"], k=k, family=row["family"], tier=row["difficulty"],
                                      difficulty=t["difficulty"], name=t["name"]))
    require((len(teacher), cumulative, len(tasks)) == (901, 57, 718), "Training pool population changed")
    return scenes, tasks


def smoke_candidates(tasks):
    by_id = {(t["scene"], t["task"]): t for t in tasks}
    fixed = [by_id[k] for k in (*PRIMARY, *RESERVE)]
    for name in ("Fleet Coordinated Takeoff and Formation", "Multiple Target Inspection"):
        fixed.append(next(t for t in tasks if t["name"].startswith(name) and t["difficulty"] == "hard"
                          and t["tier"] in ("Moderate", "Intermediate", "Hard")
                          and t["scene"] not in {r["scene"] for r in fixed}))
    return fixed


def batches(tasks):
    rng = random.Random(123)
    pools = defaultdict(list)
    for t in tasks:
        if t["tier"] in ("Moderate", "Intermediate", "Hard"):
            pools[t["family"], t["difficulty"]].append(t)
        elif t["tier"] == "Extreme" and t["difficulty"] == "medium":
            pools[t["family"], "extreme"].append(t)
    families = sorted({f for f, _ in pools})
    weights = {"medium": 0.45, "hard": 0.45, "extreme": 0.10}
    counts, used = Counter(), Counter()
    i = 0
    while True:
        batch = []
        for _ in range(4):
            tier = max(weights, key=lambda k: weights[k]*(i+1) - counts[k])
            choices = [t for t in pools[families[i % 3], tier] if t["scene"] not in {x["scene"] for x in batch}]
            least = min(used[t["task"]] for t in choices)
            task = rng.choice([t for t in choices if used[t["task"]] == least])
            batch.append(task)
            used[task["task"]] += 1
            counts[tier] += 1
            i += 1
        yield batch


def plan_for(out, scenes, batch):
    directory = out / "scenes"
    directory.mkdir(parents=True, exist_ok=True)
    items = []
    for t in batch:
        scene = scenes[t["scene"]]
        task = scene["tasks"][t["k"]]
        require(task["id"] == t["task"], "Single-task index changed")
        snapshot = {**scene, "tasks": [task]}
        name = f"{t['scene']}-{t['task']}.json"
        same_or_save(directory / name, snapshot)
        items.append((name, snapshot))
    plan = rt.make_plan("grpo-v1-online", items, snapshot_dir=directory)
    plan["protocol"].update(freeze_initial_snapshot=True, temperature=0.6)
    same_or_save(out / "plan.json", plan)
    return plan
