"""Evaluate the final R2 policy with the original SFT v3 runtime and frozen A60 wave."""

import argparse
import fcntl
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import time

from posttraining.sft.checkpoint import CONFIG, WEIGHTS
from posttraining.sft.v2.data import digest, exclusive, head, require, verify_source
from runtime import executor as rt, student_validation_v2 as validation
from runtime.student_validation import deployment_packages, same_or_save

from .r0_report import collect

EVALUATOR = "f958b4ab4d78e43af54938b4b8bc966f5c73a279"
PLAN = "7593eeedd57cf0141854e79d31527f865f22f2b0be3892be3a6b1e0371764407"
BASELINE = "b9132eea6c2a6dbe5fcedc795f7b7e8529dc485158e9248fb62dcae15e68181d"
ENVIRONMENT = "85978f7cd72ec8317ee68c2a1c600c78e952fbb9a73229b141abc7a1b9148ddd"


def terminal(training):
    result = training / "result.json"
    if result.is_file():
        state = rt.read_json(result)
        require(state["stage"] == "R2", "No terminal R2 result")
        require(state["effective_steps"] == 24 or state["stop_reason"], "R2 has not reached a stopping rule")
        return state
    error = training / "error.json"
    if error.is_file():
        reason = rt.read_json(error)["reason"]
        if reason in ("Non-finite GRPO loss", "Non-finite adapter update") or (
            "total norm of order" in reason and "non-finite" in reason
        ):
            return {"stage": "R2", "stop_reason": reason}
    return None


def last_checkpoint(training, state):
    root = training / "grpo-v1"
    log = root / "steps.jsonl"
    updates = [r for r in map(json.loads, log.read_text().splitlines()) if r["effective_update"]]
    require(updates and len(updates) == updates[-1]["step"], "Missing committed R2 updates")
    if "steps_sha256" in state:
        require(digest(log) == state["steps_sha256"] and len(updates) == state["effective_steps"], "R2 seal differs")
    row = updates[-1]
    ckpt = root / f"step-{row['step']:02}"
    require(digest(ckpt/WEIGHTS) == row["output_weights"] == rt.read_json(ckpt/CONFIG)["weights_sha256"]
            and (ckpt/"trainer.pt").is_file(), "Incomplete final checkpoint")
    return ckpt, row


def paired_wave(reference, candidate):
    a, b = reference["rows"], candidate["rows"]
    require(len(a) == len(b) == 60 and [(r["scene"], r["task"]) for r in a] ==
            [(r["scene"], r["task"]) for r in b], "Frozen 60-task order differs")
    gained = sum(y["pass"] and not x["pass"] for x, y in zip(a, b))
    lost = sum(x["pass"] and not y["pass"] for x, y in zip(a, b))
    require(candidate["passed"] - reference["passed"] == gained - lost, "Paired scores differ")
    return dict(tasks=60, passed=candidate["passed"], baseline=reference["passed"],
                gained=gained, regressed=lost, net=gained-lost)


def environment(reference):
    from posttraining.sft.v2.acceptance import idle_gpu, implementations, machine
    from posttraining.sft.v2.kernels import native_recurrent_decode
    hw = machine()
    idle_gpu(hw)
    with native_recurrent_decode() as native:
        bindings = implementations(native_recurrent=native)
    probe = "import json,importlib.metadata as m;print(json.dumps(sorted((d.metadata['Name'],d.version) for d in m.distributions())))"
    env = dict(commit=head(), machine=hw, inference_implementations=bindings, packages=deployment_packages(),
               inference_packages=sorted([d.metadata["Name"], d.version] for d in metadata.distributions()),
               context_packages=json.loads(subprocess.check_output([os.environ["FLOCKCUE_CONTEXT_PYTHON"], "-c", probe])))
    require(env == rt.read_json(reference), "Hardware, packages, evaluator or kernels differ from SFT v3")
    return env


def link(target, source):
    if not target.exists():
        target.symlink_to(source.resolve())
    require(target.resolve() == source.resolve(), f"Unexpected input at {target}")


def run(training, baseline, out, lock):
    verify_source()
    base = baseline/"validation"
    require(head() == EVALUATOR and digest(base/"plan.json") == PLAN and digest(baseline/"final.json") == BASELINE
            and digest(base/"unmerged-environment.json") == ENVIRONMENT, "Frozen SFT v3 baseline differs")
    baseline_final = rt.read_json(baseline/"final.json")
    wave = base/"epoch-3/wave-3/result.json"
    require(digest(wave) == baseline_final["waves"][2]["result_sha256"], "Baseline wave changed")
    a60 = rt.read_json(wave)
    require(a60["passed"] == 26 and len(a60["rows"]) == 60, "Unexpected SFT v3 A60 score")
    same_or_save(out/"queue.json", dict(training=str(training), registration=digest(training/"grpo-v1/registration.json"),
                 checkpoint="last_effective", evaluator=head(), driver_sha256=digest(Path(__file__)), adapter_mode="unmerged",
                 wave_order=[3], a60_baseline=26, baseline_final_sha256=BASELINE))
    print("Waiting for R2 completion or a registered early stop", flush=True)
    while (state := terminal(training)) is None:
        time.sleep(60)

    with lock.open("a") as gpu:
        fcntl.flock(gpu, fcntl.LOCK_EX)
        ckpt, last = last_checkpoint(training, state)
        arm, weight = ckpt.name, last["output_weights"]
        stage = out/"validation"
        (stage/"scenes").mkdir(parents=True, exist_ok=True)
        plan = rt.read_json(base/"plan.json")
        plan.update(name="flockcue-grpo-v1-final-a60", selection={"checkpoint":arm, "wave_order":[3]})
        plan["student"]["sft_weights_sha256"] = weight
        same_or_save(stage/"plan.json", plan)
        link(out/arm, ckpt)
        link(out/"benchmark.json", baseline/"benchmark.json")
        for scene in plan["sessions"][6:9]:
            src = base/"scenes"/scene["file"]
            require(digest(src) == scene["sha256"], "Frozen validation scene changed")
            link(stage/"scenes"/scene["file"], src)
        same_or_save(out/"summary.json", {"adapters":{arm:rt.read_json(ckpt/CONFIG)}})
        same_or_save(stage/"registration.json", dict(commit=last["source_commit"], evaluation_commit=head(),
                     plan_sha256=digest(stage/"plan.json"), terminal=state, weights_sha256=weight, baseline_plan_sha256=PLAN))
        same_or_save(stage/"unmerged-inference.json", dict(mode="unmerged", training_commit=last["source_commit"],
                     evaluation_commit=head(), adapters={arm:weight}))
        env = environment(base/"unmerged-environment.json")
        same_or_save(stage/"unmerged-environment.json", env)
        rt.use_stage(stage)
        from posttraining.sft.v2.acceptance import idle_gpu
        idle_gpu(env["machine"])
        print(f"Running {arm}, A60 (wave 3)", flush=True)
        candidate = validation.run_wave(out, plan, arm, 3, Path(os.environ["FLOCKCUE_MODEL"]), env,
                                        validation.wave_identity(out, arm, 3), idle_gpu)
        score = paired_wave(a60, candidate)
        baseline_stats, before = collect(wave.parent)
        candidate_stats, after = collect(stage/arm/"wave-3")
        require(list(before) == list(after), "Paired diagnostic order differs")
        pairs = [dict(scene=s, task=t, sft=before[s,t], grpo=after[s,t]) for s,t in before]
        same_or_save(out/"task-pairs.json", pairs)
        result = dict(checkpoint=arm, weights_sha256=weight, a60=score, tasks=60, passed=score["passed"],
                      sft=baseline_stats, grpo=candidate_stats, pairs_sha256=digest(out/"task-pairs.json"))
        same_or_save(out/"a60.json", result)
        same_or_save(out/"result.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("training", "baseline", "out", "gpu-lock"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with exclusive(args.out):
        run(args.training.resolve(), args.baseline.resolve(), args.out.resolve(), args.gpu_lock)
