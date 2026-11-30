"""Evaluate the audited BF16 merge on the sealed epoch-3 A60 wave."""

import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess

from posttraining.sft.v2.acceptance import idle_gpu, implementations, machine
from posttraining.sft.v2.data import digest, exclusive, head, require, verify_source
from posttraining.sft.v2.kernels import native_recurrent_decode
from runtime import executor as rt
from runtime import student_validation_v2 as validation
from runtime.student_validation import deployment_packages, same_or_save

from .r0_report import report

PLAN = "7593eeedd57cf0141854e79d31527f865f22f2b0be3892be3a6b1e0371764407"


def evaluate(root, baseline, audit):
    verify_source()
    stage = root / "validation"
    stage.mkdir(exist_ok=True)
    source = baseline / "validation"
    require(digest(source / "plan.json") == PLAN, "Epoch-3 plan changed")
    plan = rt.read_json(source / "plan.json")
    paths = {
        root / "epoch-3": baseline / "epoch-3",
        root / "benchmark.json": baseline / "benchmark.json",
        root / "summary.json": baseline / "summary.json",
        stage / "plan.json": source / "plan.json",
        stage / "r0-merge-audit.json": audit,
    }
    (stage / "scenes").mkdir(exist_ok=True)
    for scene in plan["sessions"][6:9]:
        original = source / "scenes" / scene["file"]
        require(digest(original) == scene["sha256"], "Wave 3 scene changed")
        paths[stage / "scenes" / scene["file"]] = original
    for destination, original in paths.items():
        if not destination.exists():
            destination.symlink_to(original.resolve())
        require(destination.resolve() == original.resolve(), f"Wrong input at {destination}")

    same_or_save(stage / "registration.json", {
        "commit": rt.read_json(source / "registration.json")["commit"], "evaluation_commit": head(),
        "plan_sha256": PLAN, "r0_audit_sha256": digest(audit), "wave_order": [3],
    })
    hw = machine()
    idle_gpu(hw)
    with native_recurrent_decode() as native:
        bindings = implementations(native_recurrent=native)
    command = "import json,importlib.metadata as m;print(json.dumps(sorted((d.metadata['Name'],d.version) for d in m.distributions())))"
    env = {"machine": hw, "inference_implementations": bindings, "packages": deployment_packages(),
           "inference_packages": sorted([d.metadata["Name"], d.version] for d in metadata.distributions()),
           "context_packages": json.loads(subprocess.check_output([os.environ["FLOCKCUE_CONTEXT_PYTHON"], "-c", command]))}
    prior = rt.read_json(source / "unmerged-environment.json")
    require(env == {k: v for k, v in prior.items() if k != "commit"}, "A60 environment changed")
    env["commit"] = head()
    same_or_save(stage / "environment.json", env)
    rt.use_stage(stage)
    identity = validation.wave_identity(root, "epoch-3", 3)
    validation.run_wave(root, plan, "epoch-3", 3, Path(os.environ["FLOCKCUE_MODEL"]), env, identity, idle_gpu)
    result = validation.verify_wave(root, plan, "epoch-3", 3)
    require(len(result["rows"]) == 60, "Incomplete A60 wave")
    print(f"Verified merged A60: {result['passed']}/60", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "baseline", "audit", "p0b"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with exclusive(args.output):
        evaluate(args.output.resolve(), args.baseline.resolve(), args.audit.resolve())
        report(args.output, args.baseline, args.p0b)
