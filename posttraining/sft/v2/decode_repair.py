"""GPU regression and paired decode timing for the inference-only recurrent repair."""
from contextlib import nullcontext
from unittest.mock import patch

import torch
from safetensors.torch import load_file, save_file

from posttraining.sft.adapter import EOS_IDS
from posttraining.sft.v2.data import digest, require
from runtime.executor import read_json, save_json


TENSORS = "442f7a3f37e25546e24501ddc128f22c1691b3446bee5390a360ec82c0aef36c"
CONFIRMATION = "e22418f82867e135a6d835e5ae7766e87e5889c41f02ac36d1599d6fd27fccfd"
TIMING_PLAN = {"new_tokens": 256, "warmup_new_tokens_per_arm_per_sample": 32,
               "pair_order": ["AB", "BA", "BA", "AB"], "A": "previous optimized", "B": "repaired",
               "prefix": "archived token ids fed back after each normal multinomial draw",
               "interval": "batch 1, CPU-streamed token 1 to token 256, excludes prefill"}


def check_step51(engine, row, attribution, out):
    require(digest(attribution / "step51.safetensors") == TENSORS and
            digest(attribution / "confirmation.json") == CONFIRMATION, "Attribution evidence changed")
    reference = load_file(attribution / "step51.safetensors")
    expected = read_json(attribution / "confirmation.json")["unforced_reference_recurrent_only"]
    require(row["seed"] == expected["seed"] and expected["first_think_end"] == len(expected["ids"]) == 114
            and expected["ids"][:50] == row["archived_generated_ids"][:50], "Frozen trajectory changed")
    tensors = {}
    step = 0
    draw = torch.multinomial

    def observe(module, args, output):
        nonlocal step
        step += 1
        if step == 51:
            tensors["logits"] = output.logits[0, -1].detach().cpu().clone()

    def capture(probs, *args, **kwargs):
        if step == 51:
            tensors["probs"] = probs[0].detach().cpu().clone()
            tensors["rng"] = torch.cuda.get_rng_state(probs.device)
        return draw(probs, *args, **kwargs)

    with engine.model.register_forward_hook(observe), patch.object(torch, "multinomial", capture):
        ids = engine.generate(row["input_ids"], 114, row["seed"], sorted(EOS_IDS))["generated_ids"]
    save_file(tensors, out / "step51.safetensors")
    matches = {k: tensors[k].dtype == reference[name].dtype and torch.equal(tensors[k], reference[name])
               for k, name in (("logits", "1111.logits"), ("probs", "1111.probs"), ("rng", "rng_before_draw51"))}
    close = expected["ids"][-1]
    result = {"task": row["task"], "seed": row["seed"], "generated_ids": ids, "unforced": True,
              "step51_matches_reference": matches, "vocab_size": tensors["probs"].numel(),
              "step51": [{"id": i, "raw_logit": tensors["logits"][i].item(), "prob": tensors["probs"][i].item()}
                         for i in (58498, 13)], "draw51": ids[50] if len(ids) >= 51 else None,
              "first_think_end": ids.index(close) + 1 if close in ids else None,
              "all_114_match": ids == expected["ids"], "tensors_sha256": digest(out / "step51.safetensors")}
    result["passed"] = all(matches.values()) and result["first_think_end"] == 114 and result["all_114_match"]
    save_json(out / "precheck.json", result)
    return result["passed"]


def timed(engine, row, arm, count):
    ids = row["archived_generated_ids"][:count]
    forced = iter(torch.tensor(ids, device=engine.model.device).view(-1, 1, 1).unbind())
    draw = torch.multinomial

    def draw_and_feed(probs, *args, **kwargs):
        draw(probs, *args, **kwargs)
        return next(forced)

    context = nullcontext if arm == "A" else engine.generation_context
    with patch.object(engine, "generation_context", context), patch.object(torch, "multinomial", draw_and_feed):
        stats = engine.generate(row["input_ids"], count, row["seed"], sorted(EOS_IDS))
    require(stats["generated_ids"] == ids, "Paired timing prefix changed")
    return stats["timing"]


def timing_summary(runs):
    tps = {}
    for arm in "AB":
        measurements = [r for r in runs if r["arm"] == arm]
        tps[arm] = sum(r["decode_tokens"] for r in measurements) / sum(r["decode_seconds"] for r in measurements)
    return {"previous_tok_s": tps["A"], "repaired_tok_s": tps["B"], "loss_pct": 100 * (1 - tps["B"] / tps["A"])}


def benchmark(engine, samples, out):
    results = {"plan": TIMING_PLAN, "runs": [], "per_sample": {}}
    count = TIMING_PLAN["new_tokens"]
    for row in samples:
        for arm in "AB":
            timed(engine, row, arm, TIMING_PLAN["warmup_new_tokens_per_arm_per_sample"])
        for pair, order in enumerate(TIMING_PLAN["pair_order"], 1):
            for arm in order:
                timing = timed(engine, row, arm, count)
                results["runs"].append({"task": row["task"], "pair": pair, "arm": arm,
                                        "decode_tokens": count - 1, **timing})
        results["per_sample"][row["task"]] = timing_summary([r for r in results["runs"] if r["task"] == row["task"]])
        save_json(out / "throughput.json", results)
        print("timed", row["task"], results["per_sample"][row["task"]], flush=True)
    results["aggregate"] = timing_summary(results["runs"])
    save_json(out / "throughput.json", results)
