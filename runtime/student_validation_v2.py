"""Prepare, execute and score the three registered waves of Raw v2 student validation."""

import argparse
import csv
import json
import math
import os
import random
import signal
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory

from posttraining.inference import FALLBACK_CONTEXT, MAX_GENERATION, SAMPLING
from posttraining.sft.adapter import FILES as TOKENIZER
from posttraining.sft.adapter import REVISION
from posttraining.sft.benchmark import PROJECTION_COUNTS
from posttraining.sft.checkpoint import CONFIG, WEIGHTS
from posttraining.sft.v2.data import (
    Pack,
    digest,
    exclusive,
    head,
    packed,
    require,
    roles,
    run_directory,
    verify_source,
)

from . import executor as rt
from . import parallel
from .student_validation import (
    check_provider,
    deployment_packages,
    launch_settings,
    same_or_save,
)

WAVES = (
    ("86336c8b", "83533bc1", "d23eb117"),
    ("90e931b1", "ccbe2537", "b3c8ded2"),
    ("72ccacd0", "0293952c", "cc14d231"),
)
ARMS = ("base", "epoch-1", "epoch-2")


def build_plan():
    require(digest(rt.ZIP) == rt.ZIP_SHA, "Benchmark archive identity differs")
    selected = {r["session_id"]: r for r in roles() if r["role"] == "internal_validation"}
    require(set(selected) == {s for wave in WAVES for s in wave}, "Expected exactly nine registered scenes")
    scenes = []
    with zipfile.ZipFile(rt.ZIP) as z:
        for wave in WAVES:
            for sid in wave:
                name = selected[sid]["source_file"]
                require(Path(name).name == name and name.endswith(sid + ".json"), "Invalid scene member")
                scene = json.loads(z.read(name))
                require(scene["id"] == sid and len(scene["tasks"]) == 20, "Scene task identity")
                scenes.append((name, scene))
    plan = rt.make_plan("flockcue-student-v2-raw-180", scenes)
    require(len({t["id"] for s in plan["sessions"] for t in s["tasks"]}) == 180, "Duplicate task")
    plan["protocol"].update(
        session_order="three registered waves, three concurrent scenes in each",
        temperature=SAMPLING["temperature"],
    )
    plan.update(
        commit=head(),
        waves=[list(w) for w in WAVES],
        workers=3,
        selection={
            "minimum_lead": 9,
            "minimum_strict_scene_wins": 2,
            "tie": "epoch-1",
            "bootstrap_draws": 10000,
            "bootstrap_seed": 123,
        },
        student={
            "base_revision": REVISION,
            "sampling": {**SAMPLING, "presence_penalty": 0.0},
            "thinking": True,
            "budgets": {
                "context_tokens": FALLBACK_CONTEXT,
                "generation_tokens": MAX_GENERATION,
                "episode_tokens": None,
            },
            "seed_rule": "uint32_be(sha256(task_id/turn)[:4])",
            "compact_receipts": True,
        },
    )
    return plan


def prepare(root):
    stage = root / "validation"
    with exclusive(root), TemporaryDirectory(dir=root) as tmp:
        draft = Path(tmp) / "validation"
        plan = build_plan()
        (draft / "scenes").mkdir(parents=True)
        with zipfile.ZipFile(rt.ZIP) as z:
            for s in plan["sessions"]:
                raw = z.read(s["file"])
                require(rt.digest(raw) == s["sha256"], "Changed validation member")
                (draft / "scenes" / s["file"]).write_bytes(raw)
        rt.save_json(draft / "plan.json", plan)
        rt.save_json(
            draft / "registration.json", {"commit": head(), "plan_sha256": digest(draft / "plan.json")}
        )
        if stage.exists():
            verified_plan(root)
        else:
            draft.rename(stage)
    return rt.read_json(stage / "registration.json")


def verified_plan(root):
    stage = root / "validation"
    rt.use_stage(stage)
    plan = rt.read_json(stage / "plan.json")
    require(
        plan == build_plan()
        and rt.read_json(stage / "registration.json")
        == {"commit": head(), "plan_sha256": digest(stage / "plan.json")},
        "Frozen validation plan changed",
    )
    for scene in plan["sessions"]:
        require(digest(rt.DATA / scene["file"]) == scene["sha256"], "Frozen scene changed")
    return plan


def wave_identity(root, arm, wave):
    stage = root / "validation"
    cfg = rt.read_json(root / arm / CONFIG) if arm != "base" else None
    unmerged = cfg is not None and (stage / "unmerged-inference.json").is_file()
    registration = rt.read_json(stage / "registration.json")
    merge_evidence = {}
    if cfg:
        require(
            rt.read_json(root / "summary.json")["adapters"][arm] == cfg,
            "Candidate differs from training export",
        )
        require(
            digest(root / arm / WEIGHTS) == cfg["weights_sha256"] and cfg["base_revision"] == REVISION,
            "Adapter identity",
        )
        if unmerged:
            amendment = rt.read_json(stage / "unmerged-inference.json")
            require(amendment["mode"] == "unmerged" and amendment["evaluation_commit"] == head()
                    and amendment["training_commit"] == registration["commit"]
                    and amendment["adapters"][arm] == cfg["weights_sha256"], "Unmerged adapter identity differs")
        elif "r0_audit_sha256" in registration:
            audit_path = stage / "r0-merge-audit.json"
            audit = rt.read_json(audit_path)
            probe = audit["samples"]["8000"]["C"]
            require(arm == "epoch-3" and wave == 3 and registration["evaluation_commit"] == head()
                    and registration["r0_audit_sha256"] == digest(audit_path)
                    and audit["weights"] == cfg["weights_sha256"] and len(audit["projections"]) == 186
                    and audit["r02_allowed"] and probe["logits_max_abs"] <= 1 and probe["greedy_matches_16"] == 16,
                    "R0 merge audit does not qualify this A60 evaluation")
            merge_evidence = {"adapter_mode": "merged_bf16", "r0_audit_sha256": registration["r0_audit_sha256"]}
        else:
            check = rt.read_json(stage / "merge-check.json")[arm]
            require(
                check["passed"] and check["weights"] == cfg["weights_sha256"] and check["commit"] == head(),
                "Unchecked adapter",
            )
    return {
        **({"adapter_mode": "unmerged", "amendment_sha256": digest(stage / "unmerged-inference.json"),
            "training_commit": registration["commit"]} if unmerged else {}),
        "arm": arm,
        "wave": wave,
        **merge_evidence,
        "plan_sha256": digest(stage / "plan.json"),
        "commit": head() if cfg else registration["commit"],
        "inference_environment_sha256": digest(stage / ("unmerged-environment.json" if unmerged else "environment.json")),
        "benchmark_sha256": digest(root / "benchmark.json"),
        "adapter": cfg,
    }


def percentile(values, q):
    items = sorted(values)
    x = (len(items) - 1) * q
    lo, hi = math.floor(x), math.ceil(x)
    return items[lo] + (x - lo) * (items[hi] - items[lo])


def verify_wave(root, plan, arm, wave, *, seal=False):
    identity = wave_identity(root, arm, wave)
    base = root / "validation" / arm / f"wave-{wave}"
    rows, latencies, prefixes, seals = [], [], {}, {}
    for scene in plan["sessions"][3 * (wave - 1) : 3 * wave]:
        sid = scene["id"]
        lane = base / sid
        settings = rt.read_json(lane / "agent-settings.json")
        provider = rt.read_json(lane / "provider.json")
        lane_id = {
            **identity,
            "scene": sid,
            "settings": digest(lane / "agent-settings.json"),
            "provider": provider,
        }
        require(
            rt.read_json(lane / "manifest.json") == {"identity_sha256": rt.digest(packed(lane_id))},
            "Scene identity changed",
        )
        directory = lane / "attempt"
        verified = parallel.verify_scene(rt, lane, plan, scene, {"directory": "attempt"})
        terminal = parallel.terminal_http_jobs(directory)
        require([r["task_id"] for r in verified] == [t["id"] for t in scene["tasks"]], "Task order changed")
        for r in verified:
            rows.append(
                {
                    "scene": sid,
                    "task": r["task_id"],
                    "pass": bool(r["task_pass"] and r["job_id"] not in terminal),
                    "timeout": r["agent_timed_out"],
                }
            )
        with (directory / "agent-traces/reproduction-metrics.jsonl").open() as f:
            events = list(map(json.loads, f))
        begins = {e["request_id"] for e in events if e["event"] == "http_start"}
        ends = [e for e in events if e["event"] in {"http_end", "http_error"}]
        require(
            begins and begins == {e["request_id"] for e in ends} and len(begins) == len(ends),
            "Incomplete HTTP timing",
        )
        latencies.extend(e["duration_seconds"] for e in ends)
        allowed = {t["id"] for t in scene["tasks"]}
        with (lane / "requests.jsonl").open() as f:
            for req in map(json.loads, f):
                require(
                    req["task_id"] in allowed and req.get("stop_reason") != "input_prefix_mismatch",
                    "Student prefix mismatch",
                )
                if "presence_penalty" in provider["sampling"]:
                    require(req.get("presence_penalty") == provider["sampling"]["presence_penalty"]
                            and req.get("system_fingerprint") == provider["system_fingerprint"],
                            "Request and provider sampling settings differ")
                if "input_ids_sha256" in req:
                    require(
                        req["input_ids_sha256"] == req["expected_input_ids_sha256"],
                        "Student/Harness token mismatch",
                    )
                    prefixes.setdefault(req["task_id"], req["input_ids_sha256"])
        seals[sid] = {
            "scene": digest(directory / "complete.json"),
            "requests": digest(lane / "requests.jsonl"),
            "settings": rt.digest(packed(settings)),
            "provider": rt.digest(packed(provider)),
        }
    expected = sum(len(s["tasks"]) for s in plan["sessions"][3 * (wave - 1) : 3 * wave])
    require(len(rows) == expected and len(prefixes) >= 3, "Missing complete wave or input-prefix evidence")
    header = rt.read_json(base / "start.json")
    require(header["identity"] == identity, "Wave launch identity changed")
    result = {
        "identity": identity,
        "seals": seals,
        "rows": rows,
        "passed": sum(r["pass"] for r in rows),
        "timeouts": sum(r["timeout"] for r in rows),
        "request_count": len(latencies),
        "latency_seconds": {
            "p50": percentile(latencies, 0.5),
            "p95": percentile(latencies, 0.95),
            "max": max(latencies),
        },
        "prefix_samples": dict(list(prefixes.items())[:3]),
        "prefix_tasks_verified": len(prefixes),
    }
    if seal:
        result["elapsed_seconds"] = time.time() - header["started"]
        rt.save_json(base / "result.json", result)
    else:
        recorded = rt.read_json(base / "result.json")
        result["elapsed_seconds"] = recorded["elapsed_seconds"]
        require(recorded == result, "Recorded wave differs from sealed scores")
    return result


def screen(first, second):
    difference = first["passed"] - second["passed"]
    wins = []
    for sid in WAVES[0]:
        wins.append(
            sum(r["pass"] for r in first["rows"] if r["scene"] == sid)
            - sum(r["pass"] for r in second["rows"] if r["scene"] == sid)
        )
    if difference >= 9 and sum(x > 0 for x in wins) >= 2:
        return ["epoch-1"]
    if difference <= -9 and sum(x < 0 for x in wins) >= 2:
        return ["epoch-2"]
    return ["epoch-1", "epoch-2"]


def verified_base(root):
    plan = verified_plan(root)
    result = [verify_wave(root, plan, "base", w) for w in (1, 2, 3)]
    return rt.digest(packed(result))


def run_wave(root, plan, arm, wave, model_path, env, identity, check_device=None):
    stage = root / "validation" / arm / f"wave-{wave}"
    if (stage / "result.json").exists():
        return verify_wave(root, plan, arm, wave)
    if stage.exists():
        scenes = plan["sessions"][3 * (wave - 1) : 3 * wave]
        if all((stage / s["id"] / "attempt/complete.json").is_file() for s in scenes):
            return verify_wave(root, plan, arm, wave, seal=True)
        require(
            not any(stage.glob("*/attempt/*.window.json")),
            f"Dispatched partial wave retained at {stage}; review before repeating exposed tasks",
        )
        stage.rename(stage.with_name(f"{stage.name}-before-dispatch-{time.time_ns()}"))
    stage.mkdir(parents=True)
    rt.save_json(stage / "start.json", {"identity": identity, "started": time.time()})
    group = plan["sessions"][3 * (wave - 1) : 3 * wave]
    tag = "base" if arm == "base" else "sft"
    stop = threading.Event()

    class Progress:
        def put(self, event):
            rt.save_json(
                stage / event["session_id"] / "progress.json",
                {"status": event["status"], "scored": sum(r["status"] == "scored" for r in event["rows"])},
            )

    with ExitStack() as stack:
        old = {s: signal.signal(s, lambda *_: stop.set()) for s in (signal.SIGINT, signal.SIGTERM)}
        stack.callback(lambda: [signal.signal(s, h) for s, h in old.items()])
        services = []
        student_pids = set()
        for scene in group:
            lane = stage / scene["id"]
            (lane / "attempt").mkdir(parents=True)
            port = rt.allocate_ports()[0]
            url = f"http://127.0.0.1:{port}/v1"
            cmd = [
                sys.executable,
                "-m",
                "posttraining.inference.server",
                "--v2",
                "--port",
                str(port),
                "--model",
                str(model_path),
                "--context-tokens",
                str(plan["student"]["budgets"]["context_tokens"]),
                "--generation-tokens",
                str(plan["student"]["budgets"]["generation_tokens"]),
                "--presence-penalty",
                str(plan["student"]["sampling"].get("presence_penalty", 0.0)),
                "--log",
                str(lane / "requests.jsonl"),
            ]
            if tag == "sft":
                cmd += ["--adapter", str(root / arm)]
                if identity.get("adapter_mode") == "unmerged":
                    cmd.append("--unmerged")
            child = rt.Child(cmd, rt.ROOT, lane / "student.log", {**os.environ, "HF_HUB_OFFLINE": "1"})
            stack.callback(child.stop)
            deadline = time.monotonic() + 300
            while True:
                rt.check_stop(stop)
                require(
                    child.process.poll() is None and time.monotonic() < deadline,
                    f"Student failed to start at {lane}",
                )
                try:
                    health = rt.API(url[:-3], "").call("GET", "/health", timeout=2)
                    break
                except (OSError, TimeoutError):
                    time.sleep(0.25)
            expected = {
                **plan,
                "student": {
                    **plan["student"],
                    "sft_weights_sha256": (identity["adapter"] or {}).get("weights_sha256"),
                },
            }
            check_provider(url, tag, expected)
            unmerged = identity.get("adapter_mode") == "unmerged"
            scope = (identity["adapter"] or {}).get("target_scope", "attn")
            count = PROJECTION_COUNTS[scope] if tag == "sft" else 0
            if unmerged:
                require(health.get("adapter_mode") == "unmerged" and health.get("active_adapter_projections") == count
                        and health.get("target_scope", "attn") == scope,
                        f"Expected {count} active unmerged {scope} projections")
            require(
                health["commit"] == head()
                and health["implementations"] == env["inference_implementations"]
                and health["template_sha256"] == TOKENIZER["chat_template.jinja"]
                and health["merged_projections"] == (0 if unmerged else count),
                "Provider differs from registered model",
            )
            if check_device:
                student_pids.update(health["device_pids"])
                check_device(env["machine"], student_pids)
            settings = launch_settings(url, tag, FALLBACK_CONTEXT)
            settings["audit_student_prefix"] = True
            rt.save_json(lane / "agent-settings.json", settings)
            rt.save_json(lane / "provider.json", health)
            lane_id = {
                **identity,
                "scene": scene["id"],
                "settings": digest(lane / "agent-settings.json"),
                "provider": health,
            }
            rt.save_json(lane / "manifest.json", {"identity_sha256": rt.digest(packed(lane_id))})
            services.append((scene, lane))
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [
                pool.submit(
                    parallel.run_scene,
                    rt,
                    lane,
                    plan,
                    scene,
                    lane / "attempt",
                    "local-student",
                    stop,
                    Progress(),
                )
                for scene, lane in services
            ]
            try:
                pending = set(futures)
                while pending:
                    completed, pending = wait(pending, timeout=5, return_when=FIRST_COMPLETED)
                    if check_device:
                        check_device(env["machine"], student_pids)
                    for future in completed:
                        result = future.result()
                        require(result["status"] == "completed", f"Scene failed: {result['error']}")
            finally:
                stop.set()
    return verify_wave(root, plan, arm, wave, seal=True)


def paired(base, chosen):
    require(
        len(base) == len(chosen) == 180
        and [(r["scene"], r["task"]) for r in base] == [(r["scene"], r["task"]) for r in chosen],
        "Pair identities",
    )
    rows = [
        {
            "scene": a["scene"],
            "task": a["task"],
            "base": int(a["pass"]),
            "selected": int(b["pass"]),
            "difference": int(b["pass"]) - int(a["pass"]),
        }
        for a, b in zip(base, chosen, strict=True)
    ]

    def summary(part):
        return {
            "n": len(part),
            "base": sum(r["base"] for r in part),
            "selected": sum(r["selected"] for r in part),
            "gained": sum(r["difference"] == 1 for r in part),
            "lost": sum(r["difference"] == -1 for r in part),
        }

    deltas = [sum(r["difference"] for r in rows if r["scene"] == s) / 20 for w in WAVES for s in w]
    rng = random.Random(123)
    draws = [sum(rng.choices(deltas, k=9)) / 9 for _ in range(10000)]
    return rows, {
        "overall": summary(rows),
        "new120": summary(rows[:120]),
        "A60": summary(rows[120:]),
        "paired_scene_bootstrap_95": [percentile(draws, 0.025), percentile(draws, 0.975)],
    }


def verify_training_checkout(root, model_path, checkout):
    """Verify the historical training, plan and base seals with their own clean source revision."""
    stage = root / "validation"
    registration = rt.read_json(stage / "registration.json")
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    require(source == registration["commit"], "The supplied checkout differs from the registered training source")
    verify = """
from pathlib import Path
import sys
from posttraining.sft.v2.data import Pack, verify_source
from posttraining.sft.v2.acceptance import accepted
from runtime.student_validation_v2 import verified_base
root, model = map(Path, sys.argv[1:])
verify_source()
accepted(root, model, Pack(root))
verified_base(root)
"""
    subprocess.run([sys.executable, "-c", verify, str(root), str(model_path)], cwd=checkout,
                   env={**os.environ, "PYTHONPATH": str(checkout)}, check=True)
    rt.use_stage(stage)
    plan = rt.read_json(stage / "plan.json")
    expected = build_plan()
    expected["commit"] = source
    require(expected == plan and digest(stage / "plan.json") == registration["plan_sha256"],
            "Current evaluation differs from the registered plan")
    return plan


def execute(root, model_path, phase, unmerged_from=None):
    import gc

    import torch

    from posttraining.sft.v2.acceptance import (
        accepted,
        comparable,
        idle_gpu,
        machine,
        merge_check,
    )

    stage = root / "validation"
    model_path = model_path.resolve()
    with exclusive(root):
        if unmerged_from:
            require(phase == "select", "Unmerged evaluation applies only to SFT selection")
            verify_source()
            plan = verify_training_checkout(root, model_path, unmerged_from.resolve())
        else:
            require(phase != "select" or not (stage / "unmerged-inference.json").exists(),
                    "Resume this run with the registered unmerged mode")
            plan = verified_plan(root)
            pack = Pack(root)
            accepted(root, model_path, pack)
        hw = machine()
        idle_gpu(hw)
        ctx_python = os.environ.get(
            "FLOCKCUE_CONTEXT_PYTHON", str(rt.ROOT / "posttraining/.venv/bin/python")
        )
        ctx_packages = json.loads(
            subprocess.check_output(
                [
                    ctx_python,
                    "-c",
                    "import json,importlib.metadata as m;print(json.dumps(sorted((d.metadata['Name'],d.version) for d in m.distributions())))",
                ],
                text=True,
            )
        )
        env = {
            "context_packages": ctx_packages,
            "machine": hw,
            "packages": deployment_packages(),
            "commit": head(),
            "inference_packages": sorted((d.metadata["Name"], d.version) for d in metadata.distributions()),
        }
        env["inference_packages"] = [list(x) for x in env["inference_packages"]]
        environment = {**env, "machine": comparable(hw)}
        if unmerged_from:
            require({**environment, "commit": plan["commit"]} == rt.read_json(stage / "environment.json"),
                    "Inference environment differs from the frozen baseline")
            summary = rt.read_json(root / "summary.json")
            require(summary["commit"] == plan["commit"] and summary["updates"] == 1267,
                    "Training summary differs from the registered run")
            same_or_save(stage / "unmerged-inference.json", {
                "mode": "unmerged", "training_commit": plan["commit"], "evaluation_commit": head(),
                "plan_sha256": digest(stage / "plan.json"), "prior_merge_check_sha256": digest(stage / "merge-check.json"),
                "adapters": {arm: summary["adapters"][arm]["weights_sha256"] for arm in ARMS[1:]},
            })
            same_or_save(stage / "unmerged-environment.json", environment)
        else:
            same_or_save(stage / "environment.json", environment)

        from posttraining.sft.v2.acceptance import implementations
        from posttraining.sft.v2.kernels import native_recurrent_decode
        with native_recurrent_decode() as native:
            env["inference_implementations"] = implementations(native_recurrent=native)

        def wave(arm, w):
            return run_wave(
                root, plan, arm, w, model_path, env, wave_identity(root, arm, w), check_device=idle_gpu
            )

        if phase == "base":
            return [wave("base", w)["passed"] for w in (1, 2, 3)]
        if not unmerged_from:
            verified_base(root)
        require(rt.read_json(root / "summary.json")["updates"] == 1267, "Missing completed training")
        first = {}
        for arm in ARMS[1:]:
            if not unmerged_from:
                merge_check(root, model_path, arm, pack)
                gc.collect()
                torch.cuda.empty_cache()
            first[arm] = wave(arm, 1)
        survivors = screen(first["epoch-1"], first["epoch-2"])
        groups = {arm: [r] for arm, r in first.items()}
        for arm in survivors:
            groups[arm].extend(wave(arm, w) for w in (2, 3))
        best = max(survivors, key=lambda arm: sum(w["passed"] for w in groups[arm]))
        base = [verify_wave(root, plan, "base", w) for w in (1, 2, 3)]
        pairs, score = paired(
            [r for w in base for r in w["rows"]], [r for w in groups[best] for r in w["rows"]]
        )
        tmp = stage / "pairs.tmp"
        with tmp.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=pairs[0].keys())
            writer.writeheader()
            writer.writerows(pairs)
        tmp.replace(stage / "pairs.csv")
        score.update(commit=head(), selected=best, stage2=survivors, groups={})
        for arm, waves in {"base": base, **groups}.items():
            all_times = []
            for n in range(1, len(waves) + 1):
                for lane in WAVES[n - 1]:
                    path = (
                        stage / arm / f"wave-{n}" / lane / "attempt/agent-traces/reproduction-metrics.jsonl"
                    )
                    with path.open() as f:
                        all_times.extend(
                            e["duration_seconds"]
                            for e in map(json.loads, f)
                            if e["event"] in {"http_end", "http_error"}
                        )
            score["groups"][arm] = {
                "status": "stage1_eliminated" if len(waves) == 1 else "complete",
                "passed": sum(w["passed"] for w in waves),
                "n": 60 * len(waves),
                "timeouts": sum(w["timeouts"] for w in waves),
                "elapsed_seconds": sum(w["elapsed_seconds"] for w in waves),
                "latency_seconds": {
                    "p50": percentile(all_times, 0.5),
                    "p95": percentile(all_times, 0.95),
                    "max": max(all_times),
                },
            }
        if unmerged_from:
            score["adapter_mode"] = "unmerged"
            score["amendment_sha256"] = digest(stage / "unmerged-inference.json")
        rt.save_json(stage / "selection.json", score)
        return score


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("prepare", "base", "select"))
    cli.add_argument("--run", type=Path, required=True)
    cli.add_argument("--model", type=Path)
    cli.add_argument("--unmerged-from", type=Path, metavar="TRAINING_CHECKOUT",
                     help="Evaluate unmerged adapters against the baseline verified by the original checkout")
    args = cli.parse_args()
    if args.unmerged_from and args.action != "select":
        cli.error("--unmerged-from requires select")
    root = run_directory(args.run)
    if args.action != "prepare" and not args.model:
        cli.error("--model is required for a live evaluation")
    print(
        json.dumps(
            prepare(root) if args.action == "prepare" else execute(root, args.model, args.action, args.unmerged_from), indent=2
        )
    )


if __name__ == "__main__":
    main()
