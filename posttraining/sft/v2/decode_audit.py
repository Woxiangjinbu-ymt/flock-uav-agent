"""Compare the deployed and native PyTorch decode paths on the three frozen v2 requests."""
import argparse
from contextlib import nullcontext
from importlib import metadata
import json
from pathlib import Path

import torch

from posttraining.inference import SAMPLING
from posttraining.inference.server import Student
from posttraining.sft import adapter, history
from posttraining.sft.v2 import acceptance
from posttraining.sft.v2.data import digest, exclusive, head, require, run_directory, verify_source
from runtime.executor import read_json, save_json
from runtime.student_validation import same_or_save


PACK = "0195029e2e847421fd84905a819be17cb15df0d6bade8d057154970f599b30fa"
WEIGHTS = "c7e828878292357fcf799e164dca03d6db05272bd7073e5315e656c7e0674770"
POINTS = (1, 64, 512)
LIMIT = 2048


def read_samples(path):
    require(digest(path) == PACK, "Frozen input pack checksum differs")
    samples = list(map(json.loads, path.read_bytes().splitlines()))
    require(len(samples) == 3 and {r["wave"] for r in samples} == {1, 2, 3}, "Expected three waves")
    for r in samples:
        ids = r["input_ids"]
        require(len(ids) == r["prompt_tokens"] and history.sha(history.canonical(ids)) == r["input_ids_sha256"],
                "Input prefix differs")
        require(len(r["archived_generated_ids"]) == LIMIT, "Expected a full truncated v2 response")
    return samples


def first_difference(left, right):
    for step, (a, b) in enumerate(zip(left, right), 1):
        if a != b:
            return step
    return min(len(left), len(right)) + 1 if len(left) != len(right) else None


def difference(left, right):
    a, b = left.double(), right.double()
    require(torch.isfinite(a).all() and torch.isfinite(b).all(), "Nonfinite raw logits")
    delta = a - b
    return {"max_abs": delta.abs().max().item(), "relative_l2": (delta.norm() / b.norm().clamp_min(1e-30)).item(),
            "optimized_top2": a.topk(2).indices.tolist(), "reference_top2": b.topk(2).indices.tolist(),
            "optimized_top2_logits": a.topk(2).values.tolist(), "reference_top2_logits": b.topk(2).values.tolist()}


def behavior(ids, close, budget=LIMIT):
    unique8 = len(set(zip(*(ids[i:] for i in range(8))))) / (len(ids) - 7) if len(ids) >= 8 else None
    return {"tokens": len(ids), "think_end_step": ids.index(close) + 1 if close in ids else None,
            "unique_token_8gram_ratio": unique8, "open_heavy_loop": len(ids) == budget and close not in ids
            and unique8 is not None and unique8 < 0.4}


class ForceToken:
    """Score the archived prefix at each step, then feed its actual next token into the cache."""
    def __init__(self, prefix_len, ids):
        self.prefix_len = prefix_len
        self.ids = ids

    def __call__(self, input_ids, scores):
        token = self.ids[input_ids.shape[-1] - self.prefix_len]
        scores.fill_(float("-inf"))
        scores[:, token] = 0
        return scores


@torch.inference_mode()
def decode(model, row, limit, *, reference=False, sample=False, positions=(), force=None, stop=None):
    prompt = torch.tensor([row["input_ids"]], dtype=torch.long, device=model.device)
    trace = {}
    step = 0

    def observe(module, args, output):
        nonlocal step
        step += 1
        if step in positions:
            trace[step] = output.logits[0, -1].detach().float().cpu().clone()

    torch.manual_seed(row["seed"])
    with acceptance.reference_ops(recurrent=True) if reference else nullcontext() as calls:
        with model.register_forward_hook(observe):
            whole = model.generate(input_ids=prompt, attention_mask=torch.ones_like(prompt),
                                   do_sample=sample, **(SAMPLING if sample else {}),
                                   max_new_tokens=limit, use_cache=True, eos_token_id=sorted(adapter.EOS_IDS),
                                   pad_token_id=model.generation_config.pad_token_id,
                                   logits_processor=[ForceToken(prompt.shape[1], force)] if force is not None else None,
                                   stopping_criteria=[stop] if stop is not None else None)
    ids = whole[0, prompt.shape[1]:].tolist()
    require(step == len(ids), "Expected one cached model forward per autoregressive token")
    if reference:
        required = acceptance.FUNCTIONS if step > 1 else ("causal_conv1d_fn", "torch_chunk_gated_delta_rule")
        require(all(calls[name] for name in required), f"Native reference functions did not execute: {calls}")
    if force is not None:
        require(ids == force[:limit], "Forced archive continuation differs")
    return ids, trace, calls


def audit(model, tok, samples, report, save):
    close = tok.convert_tokens_to_ids("</think>")
    # Check the early-stop gate for every prefix before starting any long generation.
    for row in samples:
        item = {k: row[k] for k in ("wave", "scene", "task", "turn", "seed", "prompt_tokens", "input_ids_sha256")}
        report["samples"].append(item)
        opt, a, _ = decode(model, row, 16, positions=range(1, 17))
        def early_stop(input_ids, scores):
            index = input_ids.shape[1] - row["prompt_tokens"] - 1
            return index >= len(opt) or input_ids[:, -1] != opt[index]
        ref, b, calls = decode(model, row, 16, reference=True, positions=range(1, 17), stop=early_stop)
        first = first_difference(opt, ref)
        item["greedy_gate"] = {"optimized": opt, "reference": ref, "first_difference_step": first,
                               "reference_calls": calls, "step1_logits": difference(a[1], b[1])}
        if first is not None:
            item["greedy_gate"]["at_difference"] = difference(a[first], b[first])
            report.update(status="stopped", reason="greedy_divergence_within_16", task=row["task"], step=first)
            save()
            return
        save()

    for row, item in zip(samples, report["samples"], strict=True):
        opt, _, _ = decode(model, row, LIMIT, sample=True)
        opt_behavior = behavior(opt, close)
        # Once the optimized path has finished in an open loop, observe the first reference closure live.
        def closed(input_ids, scores):
            return input_ids[:, -1] == close
        ref, _, calls = decode(model, row, LIMIT, reference=True, sample=True,
                               stop=closed if opt_behavior["open_heavy_loop"] else None)
        item["original_seed"] = {"optimized_ids": opt, "reference_ids": ref,
                                 "optimized_vs_archive_first_difference": first_difference(opt, row["archived_generated_ids"]),
                                 "first_difference_step": first_difference(opt, ref), "reference_calls": calls,
                                 "prefixes": {str(n): {"optimized": behavior(opt[:n], close, n),
                                                       "reference": behavior(ref[:n], close, n)} for n in (512, LIMIT)}}
        if opt_behavior["open_heavy_loop"] and close in ref:
            report.update(status="stopped", reason="only_optimized_loops_while_reference_closes",
                          task=row["task"], step=ref.index(close) + 1)
            save()
            return
        save()
        opt, _, _ = decode(model, row, LIMIT)
        ref, _, calls = decode(model, row, LIMIT, reference=True)
        require(opt[:16] == item["greedy_gate"]["optimized"] and ref[:16] == item["greedy_gate"]["reference"],
                "Greedy prefix changed on repeat with the long budget")
        item["greedy"] = {"optimized_ids": opt, "reference_ids": ref, "reference_calls": calls,
                          "first_64_identical": opt[:64] == ref[:64], "first_difference_step": first_difference(opt, ref),
                          "tokens_at_512": [len(opt[:512]), len(ref[:512])]}
        force = row["archived_generated_ids"]
        _, a, _ = decode(model, row, max(POINTS), positions=POINTS, force=force)
        _, b, calls = decode(model, row, max(POINTS), positions=POINTS, force=force, reference=True)
        item["archived_prefix_logits"] = {str(k): difference(a[k], b[k]) for k in POINTS}
        item["archived_prefix_reference_calls"] = calls
        save()
    report.update(status="passed")
    save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("inputs", "model", "adapter", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--attribution", type=Path, help="Verify the repair before P0.2, then benchmark paired throughput")
    args = parser.parse_args()
    verify_source()
    samples = read_samples(args.inputs)
    require(digest(args.adapter / "adapter.safetensors") == WEIGHTS, "Wrong epoch-2 weights")
    out = run_directory(args.out)
    with exclusive(out):
        require(not (out / "result.json").exists(), "Preserve the existing GPU audit result")
        hw = acceptance.machine()
        acceptance.idle_gpu(hw)
        student = Student(args.model, args.adapter, out / "requests.jsonl", 49152, LIMIT, v2=True, unmerged=True)
        require(student.fingerprint == WEIGHTS, "Unexpected adapter loaded")
        plan = {"commit": head(), "samples_sha256": PACK, "order": [r["task"] for r in samples],
                "hardware": hw, "provider": student.info, "transformers": metadata.version("transformers"),
                "greedy_stop_through_step": 16, "budgets": [512, LIMIT], "same_prefix_logit_steps": POINTS,
                "sampling_stop": "open think block at 2048 and token u8<0.4 on optimized, reference closes think",
                "logits_reference_prefix": "identical archived continuation through the preceding token"}
        if args.attribution:
            from . import decode_repair
            parent = read_json(args.attribution / "plan.json")
            require(digest(args.attribution / "plan.json") == "b92563f622be95e6bf84c150bc9a916bc9654acdf037f01b6d813f526103e733"
                    and hw == parent["hardware"], "Expected the frozen GPU and optimized training bindings")
            changed = {k for k, v in hw["implementations"].items() if student.info["implementations"][k] != v}
            require(changed == {"torch_recurrent_gated_delta_rule"}, "Expected exactly one inference binding change")
            plan.update(step51_reference_sha256=decode_repair.TENSORS, step114_reference_sha256=decode_repair.CONFIRMATION,
                        candidate="v2 deployed inference with native recurrent gated-delta", timing=decode_repair.TIMING_PLAN)
        same_or_save(out / "plan.json", plan)
        report = {"status": "running", "plan_sha256": digest(out / "plan.json"), "samples": []}
        def save():
            save_json(out / "result.json", report)
            print(report["status"], [(s["task"], list(s)[-1]) for s in report["samples"]], flush=True)
        if args.attribution:
            row = next(r for r in samples if r["task"] == "4e811099")
            if not decode_repair.check_step51(student.engine, row, args.attribution, out):
                report.update(status="stopped", reason="step51_or_step114_repair_regression", task=row["task"])
                save()
                return
            print("passed step 51 and step 114", flush=True)
        with student.engine.generation_context():
            audit(student.engine.model, student.tokenizer, samples, report, save)
        if args.attribution and report["status"] == "passed":
            decode_repair.benchmark(student.engine, samples, out)


if __name__ == "__main__":
    main()
