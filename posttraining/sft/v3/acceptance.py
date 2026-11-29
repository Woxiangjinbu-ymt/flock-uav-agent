"""GPU acceptance on clean-4096. Warmup and timing weights are discarded."""

import argparse
from bisect import bisect_right
import gc
import gzip
import json
from pathlib import Path
import random
from statistics import median
import time

import torch

from posttraining.inference.weights import verify_weights
from posttraining.sft.train import digest
from posttraining.sft.v2 import acceptance as gpu
from posttraining.sft.v2.data import exclusive, head, require, updates, verify_source
from posttraining.sft.v2.trainer import optimizer_for, set_recompute
from runtime.executor import read_json, save_json
from .data import TrainingPack
from .trainer import MODES, RECIPE, denominator, fresh, numerator, segment_sums

MEMORY_GIB = 85
MAX_EPOCH_SECONDS = 8 * 3600


def selection(pack):
    seq = pack.sequences
    spans = [s for _, group in seq for s in group]
    numeric = [min(spans, key=lambda s: abs(s[2] - n)) for n in (8000, 20000, 31000)]
    numeric.append(max(spans, key=lambda s: s[2]))
    lengths = [n for n, _ in seq]
    cases = {
        str(n): min(range(len(seq)), key=lambda i: abs(lengths[i] - n)) for n in (8000, 16000, 24000, 33000)
    }
    longest = max(range(len(seq)), key=lengths.__getitem__)
    cases["longest"] = longest
    cases["dense"] = max(range(len(seq)), key=lambda i: sum(b - a for _, a, b in seq[i][1]))
    rng = random.Random(123)
    # Twenty independently selected sequences, including actual shared spans,
    # a recalled long response, a fallback above 40K, and the longest sequence.
    picked = [longest]
    for pred in (
        lambda i: lengths[i] > 40000 and any("fallback" in pack.tags[r - 1] for r, _, _ in seq[i][1]),
        lambda i: len(seq[i][1]) > 1 and any(b - a > 2048 for _, a, b in seq[i][1]),
    ):
        if not any(pred(i) for i in picked):
            picked.append(rng.choice([i for i in range(len(seq)) if pred(i)]))
    for single in (True, False):
        pool = [i for i in range(len(seq)) if i not in picked and (len(seq[i][1]) == 1) == single]
        picked.extend(rng.sample(pool, 10 - sum((len(seq[i][1]) == 1) == single for i in picked)))
    return {"numeric_spans": numeric, "prefix_sequences": picked, "timing_sequences": cases}


def original_rows(pack, numbers):
    with gzip.open(pack.folder / "train.jsonl.gz", "rb") as stream:
        rows = {i: json.loads(line)["input_ids"] for i, line in enumerate(stream, 1) if i in numbers}
    require(rows.keys() == numbers, "Incomplete standalone input coverage")
    return rows


def measure(model_path, pack, case, mode):
    model = fresh(model_path)
    set_recompute(model, True)
    optimizer = optimizer_for(model, True)
    n, spans = pack.sequences[case]
    ids = pack.ids(case, "cuda")
    weight = denominator(spans, pack.thought, mode)
    samples = []
    for _ in range(4):
        optimizer.zero_grad(set_to_none=True)
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
        start = time.perf_counter()
        sums = segment_sums(model, ids, spans, pack.thought)
        loss = numerator(sums, spans, mode) / weight
        loss.backward()
        torch.cuda.synchronize()
        fb = time.perf_counter()
        norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
        optimizer.step()
        torch.cuda.synchronize()
        end = time.perf_counter()
        sample = {
            "seconds": end - start,
            "forward_backward_seconds": fb - start,
            "optimizer_seconds": end - fb,
            "loss": loss.item(),
            "grad_norm": norm.item(),
            "allocated_gib": torch.cuda.max_memory_allocated() / 2**30,
            "reserved_gib": torch.cuda.max_memory_reserved() / 2**30,
        }
        require(torch.isfinite(loss).item(), "Nonfinite timing loss")
        samples.append(sample)
        if sample["reserved_gib"] > MEMORY_GIB:
            break
    secs = median(x["seconds"] for x in samples[1:] or samples)
    return {
        "sequence": case,
        "length": n,
        "decisions": len(spans),
        "supervised_tokens": sum(b - a for _, a, b in spans),
        "samples": samples,
        "median_seconds": secs,
        "input_tokens_per_second": n / secs,
        "peak_reserved_gib": max(x["reserved_gib"] for x in samples),
        "peak_allocated_gib": max(x["allocated_gib"] for x in samples),
    }


def estimate(pack, timings):
    # Interpolate forward/backward by sequence length. Apply the optimizer cost
    # once per real accumulated update rather than once per timing microbatch.
    pts = sorted(
        (r["length"], median(x["forward_backward_seconds"] for x in r["samples"][1:]))
        for name, r in timings.items()
        if name != "dense"
    )
    xs = [x for x, _ in pts]
    fb = 0.0
    for n, _ in pack.sequences:
        right = max(1, min(len(pts) - 1, bisect_right(xs, n)))
        (x, a), (y, b) = pts[right - 1 : right + 1]
        fb += max(0.0, a + (b - a) * (n - x) / (y - x))
    opt = median(x["optimizer_seconds"] for r in timings.values() for x in r["samples"][1:])
    batches, seconds = [], []
    for epoch in range(RECIPE["epochs"]):
        groups = list(updates(pack.sequences, epoch, 12))
        size = len(groups) - int(
            len(groups) > 1 and sum(len(pack.sequences[i][1]) for i in groups[-1]) < 12
        )
        batches.append(size)
        seconds.append(fb + size * opt)
    return {
        "updates_per_epoch": batches,
        "epoch_seconds": seconds,
        "total_seconds": sum(seconds),
        "estimated_input_tokens_per_second": pack.manifest["counts"]["merged_tokens"] / max(seconds),
        "estimated_supervised_tokens_per_second": pack.manifest["counts"]["supervised_tokens"]
        / max(seconds),
    }


def run(root, folder, model_path, mode):
    verify_source()
    require(not (root / "registration.json").exists(), "Use a fresh acceptance directory")
    pack = TrainingPack(folder)
    picks = selection(pack)
    reg = {
        "commit": head(),
        "pack_sha256": pack.release_sha256,
        "recipe": RECIPE,
        "loss_weighting": mode,
        "recompute": "on",
        "selection": picks,
        "memory_limit_gib": MEMORY_GIB,
        "epoch_limit_seconds": MAX_EPOCH_SECONDS,
        "tolerances": {
            "loss_abs_or_rel": 0.02,
            "gradient_cosine": 0.97,
            "gradient_norm_rel": 0.1,
            "prefix_loss_abs": 0.001,
        },
        "warmup": 1,
        "timed_steps": 3,
    }
    save_json(root / "registration.json", reg)
    print("Frozen registration", digest(root / "registration.json"), flush=True)
    hw = gpu.machine()
    require("RTX PRO 6000" in hw["gpu"].upper(), "Expected RTX PRO 6000")
    gpu.idle_gpu(hw)
    env = {"machine": hw, "base_sha256": verify_weights(model_path)}
    model = fresh(model_path)
    parameters = [p for p in model.parameters() if p.requires_grad]
    require(
        len(parameters) == 372 and all(p.dtype == torch.float32 for p in parameters), "Route A trainables"
    )
    env.update(trainable_tensors=len(parameters), trainable_parameters=sum(p.numel() for p in parameters))
    del parameters
    save_json(root / "environment.json", env)
    set_recompute(model, True)

    def means(model, ids, spans):
        sums = segment_sums(model, ids, spans, pack.thought)
        return sums.sum(1) / sums.new_tensor([b - a for _, a, b in spans])

    def weighted(model, ids, spans):
        sums = segment_sums(model, ids, spans, pack.thought)
        return (numerator(sums, spans, mode) / denominator(spans, pack.thought, mode)).reshape(1)

    trace = gpu.trace(model, pack, loss_fn=weighted, sequence=picks["timing_sequences"]["8000"])
    save_json(root / "operators.json", trace)
    require(
        "aten::_scaled_dot_product_flash_attention_backward" in trace["sdpa_backward"]
        and "aten::_scaled_dot_product_flash_attention" in trace["sdpa_forward"],
        "Flash SDPA not observed",
    )
    print("Operator profile passed", flush=True)
    wanted = {r for r, _, _ in picks["numeric_spans"]}
    for i in picks["prefix_sequences"]:
        wanted.update(r for r, _, _ in pack.sequences[i][1])
    originals = original_rows(pack, wanted)
    kernels = []
    for span in picks["numeric_spans"]:
        r, a, b = span
        ids = torch.tensor([originals[r]], device="cuda")
        opt = gpu.checked_gradient(model, ids, span, weighted)
        with gpu.reference_ops() as calls:
            ref = gpu.checked_gradient(model, ids, span, weighted)
        require(
            all(calls.values()) and len(opt[1]) == len(ref[1]) == env["trainable_parameters"],
            "Incomplete optimized/reference comparison",
        )
        row = gpu.kernel_row(r, b, opt, ref)
        del opt, ref
        kernels.append(row)
        save_json(root / "kernels.json", kernels)
        print("Numerics", r, b, row["passed"], flush=True)
    model.zero_grad(set_to_none=True)
    diffs = []
    with torch.no_grad():
        for i in picks["prefix_sequences"]:
            length, spans = pack.sequences[i]
            ids = pack.ids(i, "cuda")
            values = means(model, ids, spans).tolist()
            for span, v in zip(spans, values, strict=True):
                r, a, b = span
                require(originals[r] == ids[0, :b].tolist(), "Merged prefix differs from original row")
                ref = means(model, torch.tensor([originals[r]], device="cuda"), [span]).item()
                diffs.append(
                    {
                        "sequence": i,
                        "length": length,
                        "row": r,
                        "target_tokens": b - a,
                        "merged": v,
                        "standalone": ref,
                        "delta": abs(v - ref),
                        "fallback": "fallback" in pack.tags[r - 1],
                    }
                )
            save_json(root / "prefix.json", diffs)
    del model, ids
    gc.collect()
    torch.cuda.empty_cache()
    timings = {}
    for name, case in picks["timing_sequences"].items():
        gc.collect()
        torch.cuda.empty_cache()
        timings[name] = measure(model_path, pack, case, mode)
        save_json(root / "timings.json", timings)
        require(timings[name]["peak_reserved_gib"] <= MEMORY_GIB, f"Memory gate failed at {name}")
        print(
            "Timing", name, timings[name]["median_seconds"], timings[name]["peak_reserved_gib"], flush=True
        )
    eta = estimate(pack, timings)
    flags = {
        "operators": True,
        "numerics": all(r["passed"] for r in kernels),
        "prefix": all(x["delta"] <= 1e-3 for x in diffs),
        "memory": True,
        "time": max(eta["epoch_seconds"]) <= MAX_EPOCH_SECONDS,
    }
    report = {
        "passed": all(flags.values()),
        "gates": flags,
        "estimate": eta,
        "checkpoint_off_max_tokens": 0,
        "sha256": {p.name: digest(p) for p in sorted(root.glob("*.json"))},
    }
    save_json(root / "benchmark.json", report)
    print(json.dumps(report), flush=True)
    require(report["passed"], "P2.2 gate failed")


def accepted(root, model_path, pack, mode):
    report = read_json(root / "benchmark.json")
    reg = read_json(root / "registration.json")
    require(
        report["passed"]
        and all(digest(root / n) == v for n, v in report["sha256"].items())
        and reg["commit"] == head()
        and reg["pack_sha256"] == pack.release_sha256
        and reg["recipe"] == RECIPE
        and reg["loss_weighting"] == mode,
        "Acceptance identity differs",
    )
    require(
        set(report["sha256"])
        == {
            "registration.json",
            "environment.json",
            "operators.json",
            "kernels.json",
            "prefix.json",
            "timings.json",
        },
        "Incomplete acceptance evidence",
    )
    picks = selection(pack)
    kernels = read_json(root / "kernels.json")
    prefixes = read_json(root / "prefix.json")
    timings = read_json(root / "timings.json")
    ops = read_json(root / "operators.json")
    require(
        reg["selection"] == picks
        and reg["recompute"] == "on"
        and report["checkpoint_off_max_tokens"] == 0
        and [r["row"] for r in kernels] == [r for r, _, _ in picks["numeric_spans"]]
        and all(gpu.kernel_ok(r) for r in kernels)
        and [(p["sequence"], p["row"]) for p in prefixes]
        == [(i, r) for i in picks["prefix_sequences"] for r, _, _ in pack.sequences[i][1]]
        and all(0 <= p["delta"] <= 0.001 for p in prefixes)
        and {n: r["sequence"] for n, r in timings.items()} == picks["timing_sequences"]
        and all(len(r["samples"]) == 4 and r["peak_reserved_gib"] <= MEMORY_GIB for r in timings.values())
        and report["estimate"] == estimate(pack, timings)
        and max(report["estimate"]["epoch_seconds"]) <= MAX_EPOCH_SECONDS
        and "aten::_scaled_dot_product_flash_attention_backward" in ops["sdpa_backward"]
        and ops["conv_backward"]
        and ops["state_forward"]
        and ops["state_backward"],
        "Recorded measurements fail P2.2 thresholds",
    )
    env = read_json(root / "environment.json")
    hw = gpu.machine()
    gpu.idle_gpu(hw)
    require(
        gpu.comparable(hw) == gpu.comparable(env["machine"])
        and verify_weights(model_path) == env["base_sha256"],
        "Accepted hardware or base changed",
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("pack", "model", "run"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--loss-weighting", choices=MODES, default="token")
    args = parser.parse_args()
    args.run.mkdir(parents=True, exist_ok=True)
    with exclusive(args.run):
        run(args.run, args.pack, args.model, args.loss_weighting)


if __name__ == "__main__":
    main()
