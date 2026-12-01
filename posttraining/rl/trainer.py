"""Run the gated epoch-3 M1 smoke and, on acceptance, 24 effective GRPO updates."""

import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

import torch
from safetensors.torch import load_file
from posttraining.sft.adapter import REVISION
from posttraining.sft.benchmark import load_text_model
from posttraining.sft.checkpoint import load_adapter, save_adapter, WEIGHTS
from posttraining.sft.v2.acceptance import machine, idle_gpu
from posttraining.sft.v2.data import digest, exclusive, head, require, run_directory, verify_source
from runtime.executor import read_json, save_json
from runtime.student_validation import same_or_save

from .demo import ROLLOUT, SAMPLER, sample_groups
from .objective import BETA, CLIP, TIS_MAX_RATIO, active_samples, adapter_parameters, cache_reference, update
from .pool import batches, build, plan_for, smoke_candidates
from .r0_merge_audit import WEIGHTS as INITIAL

STEPS = 24


def learning_rate(step):
    if step <= 2:
        return step * 1e-6
    return 5e-7 + 0.5 * 1.5e-6 * (1 + math.cos(math.pi * (step - 2) / (STEPS - 2)))


def behavior(groups):
    samples = [s for group in groups for s in group]
    n = len(samples)
    turns = sum(s["turns"] for s in samples)
    metrics = {name:sum(s[key] for s in samples)/n for name,key in (
        ("rollout_pass_rate","reward"), ("sim_pass_rate","sim_pass"), ("timeout_rate","timeout"),
        ("truncation_422_rate","truncated"), ("format_error_rate","format_error"), ("clean_fail_rate","clean_fail"))}
    metrics.update(mean_turns=turns/n, mean_think_tokens_per_turn=sum(s["thinking_tokens"] for s in samples)/turns,
                   mean_comp_tokens_per_turn=sum(s["tokens"] for s in samples)/turns,
                   mean_wall_seconds=sum(s["wall_seconds"] for s in samples)/n,
                   active_groups=sum(len({s["reward"] for s in g})>1 for g in groups))
    return metrics


def train_step(args, current, active, step, target):
    started = time.monotonic()
    torch.cuda.empty_cache()
    torch.cuda.reset_peak_memory_stats()
    model = load_text_model(args.model).eval()
    cfg = load_adapter(model, args.adapter, REVISION)
    cache_reference(model, active, "cuda")
    if current != args.adapter:
        weights = load_file(current/WEIGHTS)
        with torch.no_grad():
            for name, p in model.named_parameters():
                if name in weights:
                    p.copy_(weights[name])
    params = adapter_parameters(model, cfg["target_scope"])
    optimizer = torch.optim.AdamW(params, lr=learning_rate(step), betas=(0.9,0.999), weight_decay=0., fused=True)
    if current != args.adapter:
        saved = torch.load(current/"trainer.pt",map_location="cpu",weights_only=True)
        require(saved["step"] == step-1, "Optimizer and policy checkpoint differ")
        optimizer.load_state_dict(saved["optimizer"])
        optimizer.param_groups[0]["lr"] = learning_rate(step)
    metrics = update(model, params, optimizer, active, "cuda")
    with TemporaryDirectory(dir=target.parent) as tmp:
        ckpt = Path(tmp)/"checkpoint"
        export = save_adapter(model, ckpt, cfg["rank"], cfg["alpha"], REVISION)
        torch.save(dict(step=step, optimizer=optimizer.state_dict()),ckpt/"trainer.pt")
        metrics.update(output_weights=export["weights_sha256"],learning_rate=learning_rate(step),
                       peak_reserved_gib=torch.cuda.max_memory_reserved()/2**30,step_train_seconds=time.monotonic()-started)
        save_json(ckpt/"update.json",metrics)
        ckpt.rename(target)
    return metrics


def measured_step(args, root, current, groups, step):
    metrics = behavior(groups)
    active = active_samples(groups)
    if active:
        checkpoint = root / f"step-{step:02}"
        if checkpoint.exists():
            update_info = read_json(checkpoint/"update.json")
            require(update_info["output_weights"]==digest(checkpoint/WEIGHTS), "Checkpoint changed")
        else:
            update_info = train_step(args,current,active,step,checkpoint)
        metrics.update(update_info, skipped_zero_var=False)
    else:
        metrics.update(effective_update=False, skipped_zero_var=True, replayed_tokens=0,step_train_seconds=0,
                       tis_capped_tokens=0, tis_cap_frac=0.)
    return metrics


def sample(args, folder, scenes, tasks, adapter, seed_tag, prior_seconds=0.):
    plan = plan_for(folder, scenes, tasks)
    start = time.monotonic()
    groups = sample_groups(folder,plan,args.model,adapter,seed_tag)
    elapsed = prior_seconds + time.monotonic()-start
    save_json(folder/"sampling.json",dict(seconds=elapsed,groups=groups))
    return groups, elapsed


def smoke(args, root, scenes, tasks):
    root.mkdir(exist_ok=True)
    candidates = smoke_candidates(tasks)
    same_or_save(root/"smoke_candidates.json",candidates)
    groups, elapsed = sample(args,root/"primary",scenes,candidates[:2],args.adapter,"smoke")
    for i, reserve in enumerate(candidates[2:]):
        if active_samples(groups):
            break
        extra,t = sample(args,root/f"reserve-{i+1}",scenes,[reserve],args.adapter,"smoke")
        groups.extend(extra)
        elapsed += t
    metrics = measured_step(args,root,args.adapter,groups,1)
    # Four groups per R2 batch. Charge the full observed per-group rollout and active-group replay time.
    replay = metrics["step_train_seconds"]
    projected = STEPS * (4 * elapsed/len(groups) + 4 * replay/max(1,metrics["active_groups"])) / 3600
    gates = dict(nonzero=metrics["effective_update"], numerical=metrics.get("p95_abs_log_ratio",math.inf)<=0.15
                 and metrics.get("max_abs_log_ratio",math.inf)<=0.80, tis=metrics["tis_cap_frac"]<0.01,
                 clipping=metrics.get("clip_frac",1)<0.05, reference=metrics.get("mean_kl",1)<1e-3,
                 tensors=metrics.get("changed_tensors",0)==372, gradient=metrics.get("grad_norm",0)>0,
                 delta=metrics.get("adapter_delta_l2",0)>0, replay=metrics["replayed_tokens"]>0,
                 memory=metrics.get("peak_reserved_gib",float("inf"))<=85, time=projected<=24)
    result = dict(**metrics, step_rollout_seconds=elapsed, mean_kl_at_init=metrics.get("mean_kl"),
                  estimated_r2_hours=projected,rollout_passed=sum(s["reward"] for g in groups for s in g),
                  groups=groups,gates=gates,passed=all(gates.values()))
    save_json(root/"result.json",result)
    return result


def stop_reason(history):
    last=history[-1]
    if not last["skipped_zero_var"] and not last["effective_update"]:
        return "active batch did not update weights"
    for metric,limit,n in (("mean_kl",.25,3),("clip_frac",.30,3),("max_abs_log_ratio",1.,3),("format_error_rate",.10,4)):
        if len(history)>=n and all(s.get(metric,0)>limit for s in history[-n:]):
            return metric
    if len(history)>=3 and all(s.get("clip_frac",0)>.30 or s.get("max_abs_log_ratio",0)>1 for s in history[-3:]):
        return "importance ratios"
    if len(history)>=4 and all(s["active_groups"]==0 for s in history[-4:]):
        return "four zero-variance batches"
    if len(history)>=8 and all(s["rollout_pass_rate"]<sum(x["rollout_pass_rate"] for x in history[-8:-4])/4-.15
                              for s in history[-4:]):
        return "four depressed pass rates"


def formal(args, root, scenes, tasks, registered_commit, prior_seconds):
    root.mkdir(exist_ok=True)
    pool_file=root/"train_pool.json"
    same_or_save(pool_file,dict(seed=123,tasks=tasks))
    same_or_save(root/"registration.json",dict(pool_sha256=digest(pool_file),source_commit=registered_commit,initial=INITIAL,
                 steps=STEPS,group=4,batch=4,beta=BETA,clip=CLIP,tis_max_ratio=TIS_MAX_RATIO,**ROLLOUT,
                 evaluation_adapter_mode="unmerged",sampling={**SAMPLER,"presence_penalty":1.5},
                 learning_rates=[learning_rate(i) for i in range(1,STEPS+1)]))
    log=root/"steps.jsonl"
    history=[json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    schedule=batches(tasks)
    for row in history:
        require(row["tasks"]==[t["task"] for t in next(schedule)], "Resume schedule differs")
    step=sum(x["effective_update"] for x in history)
    while step < STEPS and not (history and stop_reason(history)):
        i=len(history)+1
        current=root/f"step-{step:02}" if step else args.adapter
        batch=next(schedule)
        folder=root/f"batch-{i:03}"
        receipt=folder/"sampling.json"
        if receipt.exists():
            saved=read_json(receipt)
            groups,elapsed=saved["groups"],saved["seconds"]
            require(all(digest(Path(s["requests"]))==s["requests_sha256"] for g in groups for s in g),"Replay log changed")
        else:
            groups,elapsed=sample(args,folder,scenes,batch,current,f"r2-{i}",prior_seconds.get(folder.name,0.))
        metrics=measured_step(args,root,current,groups,step+1)
        step+=int(metrics["effective_update"])
        row=dict(batch=i,step=step,source_commit=head(),tasks=[t["task"] for t in batch],step_rollout_seconds=elapsed,
                 sampling_sha256=digest(receipt),**metrics)
        history.append(row)
        tmp=log.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r,allow_nan=False)+"\n" for r in history))
        os.replace(tmp,log)
        print(f"R2 batch {i}, effective steps {step}/{STEPS}",flush=True)
        if metrics["effective_update"] and step == 8:
            summary = {k:row[k] for k in ("batch","step","rollout_pass_rate","truncation_422_rate","timeout_rate",
                       "mean_comp_tokens_per_turn","mean_kl","clip_frac","tis_cap_frac","adapter_delta_l2")}
            save_json(root/"step-08-summary.json", summary)
            print("R2 step 08", json.dumps(summary), flush=True)
    return dict(effective_steps=step,batches=len(history),stop_reason=stop_reason(history),steps_sha256=digest(log))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("out","adapter","pack","model"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--resume",action="store_true")
    args=parser.parse_args()
    args.adapter=args.adapter.resolve()
    out=run_directory(args.out)
    with exclusive(out):
        verify_source()
        require(args.resume or not (out/"source.json").exists(),"Use --resume for an existing campaign")
        require(digest(args.adapter/WEIGHTS)==INITIAL, "R0 epoch-3 checkpoint differs")
        registered_commit = head()
        prior_seconds = {}
        receipt = out/"resumes"/f"{registered_commit}.json"
        if args.resume and receipt.exists():
            repair = read_json(receipt)
            require(repair["source_sha256"] == digest(out/"source.json") and
                    repair["registration_sha256"] == digest(out/"grpo-v1/registration.json"),
                    "Resume receipt differs from the frozen campaign")
            registered_commit = read_json(out/"source.json")["commit"]
            prior_seconds = repair["prior_rollout_seconds"]
        same_or_save(out/"source.json",dict(commit=registered_commit,adapter=INITIAL,pack=digest(args.pack/"manifest.json"),
                                            mode="M1",rollout=ROLLOUT["adapter_mode"],**ROLLOUT,
                                            tis_max_ratio=TIS_MAX_RATIO,workers=4))
        try:
            idle_gpu(machine())
            scenes,tasks=build(args.pack)
            r1=out/"grpo-smoke-v1"
            result=read_json(r1/"result.json") if (r1/"result.json").exists() else smoke(args,r1,scenes,tasks)
            if result["passed"]:
                status=formal(args,out/"grpo-v1",scenes,tasks,registered_commit,prior_seconds)
                save_json(out/"result.json",dict(stage="R2",**status))
            else:
                save_json(out/"result.json",dict(stage="R1",passed=False,failed=[k for k,v in result["gates"].items() if not v]))
        except Exception as exc:
            save_json(out/"error.json",dict(type=type(exc).__name__,reason=str(exc)))
            raise


if __name__ == "__main__":
    main()
