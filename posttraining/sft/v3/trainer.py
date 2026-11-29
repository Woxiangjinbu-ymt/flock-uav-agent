"""Route A training objective and epoch diagnostics on the accepted clean pack."""

import argparse
from bisect import bisect_left
from pathlib import Path

import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint

from posttraining.sft import benchmark
from posttraining.sft.adapter import REVISION
from posttraining.sft.train import digest
from posttraining.sft.v2.data import exclusive, head, require, verify_source
from posttraining.sft.v2.trainer import fit, probes, set_recompute
from runtime.executor import read_json, save_json
from .data import TrainingPack

MODES = ("token", "action_weighted", "decision")
BINS = ("<=50", "51-150", "151-400", "401-1000", "1001-2048", ">2048")
CATEGORIES = ("rejected_receipt", "initial_pass", "short", "late", "fallback", "other", "over_2048")
RECIPE = {
    "rank": 32,
    "alpha": 64,
    "target_scope": "attn_mlp",
    "epochs": 3,
    "seeds": [123, 124, 125],
    "min_decisions_per_update": 12,
    "merge_short_tail": True,
    "gradient_clip": 1.0,
    "lr_peak": 1e-4,
    "lr_floor": 1e-5,
    "warmup": 0.03,
    "schedule": "cosine",
    "optimizer": "fused AdamW",
    "betas": [0.9, 0.999],
    "eps": 1e-8,
    "weight_decay": 0.01,
    "base_revision": REVISION,
    "base_dtype": "bfloat16",
    "adapter_dtype": "float32",
}


def fresh(model_path):
    torch.manual_seed(123)
    model = benchmark.load_text_model(model_path)
    counts, _ = benchmark.attach_lora(model, 32, 64, include_mlp=True)
    require(
        sum(counts.values()) == 186
        and all(counts[f"mlp.{name}"] == 24 for name in ("up_proj", "down_proj", "gate_proj")),
        "Expected attention and all 72 MLP projections",
    )
    return model.train()


def segment_sums(model, ids, spans, thought):
    """Differentiable, unweighted CE sums, one [reasoning, action] pair per decision."""
    hidden = model.model(input_ids=ids, use_cache=False, return_dict=True).last_hidden_state[0]

    def project(states, target, split):
        ce = F.cross_entropy(model.lm_head(states).float(), target, reduction="none")
        return torch.stack((ce[:split].sum(), ce[split:].sum()))

    sums = []
    for row, start, end in spans:
        boundary = start + thought[row - 1]
        parts = []
        for lo in range(start, end, 512):
            hi = min(lo + 512, end)
            args = hidden[lo - 1 : hi - 1], ids[0, lo:hi], max(0, min(hi, boundary) - lo)
            if torch.is_grad_enabled():
                parts.append(checkpoint(project, *args, use_reentrant=False, preserve_rng_state=False))
            else:
                parts.append(project(*args))
        sums.append(torch.stack(parts).sum(0))
    return torch.stack(sums)


def denominator(spans, thought, mode):
    if mode == "decision":
        return len(spans)
    tokens = sum(b - a for _, a, b in spans)
    return tokens - (0.6 * sum(thought[r - 1] for r, _, _ in spans) if mode == "action_weighted" else 0)


def numerator(sums, spans, mode):
    if mode == "decision":
        return (sums.sum(1) / sums.new_tensor([b - a for _, a, b in spans])).sum()
    if mode == "action_weighted":
        return 0.4 * sums[:, 0].sum() + sums[:, 1].sum()
    require(mode == "token", "Unknown weighting")
    return sums.sum()


def backward_update(model, pack, group, identity, device, spans):
    mode = identity["loss_weighting"]
    denom = denominator(spans, pack.thought, mode)
    pairs = []
    values = []
    for i in group:
        length, ranges = pack.sequences[i]
        set_recompute(model, length > identity["checkpoint_off_max_tokens"])
        sums = segment_sums(model, pack.ids(i, device), ranges, pack.thought)
        loss = numerator(sums, ranges, mode) / denom
        loss.backward()
        pairs.append(sums.detach())
        values.append(loss.detach())
    segments = torch.cat(pairs).cpu().tolist()
    per_row = [(s + t) / (b - a) for (s, t), (_, a, b) in zip(segments, spans, strict=True)]
    return per_row, torch.stack(values).sum().item(), {"segment_ce_sums": segments}


def epoch_stats(records, pack):
    def empty(names):
        return {n: {"tokens": 0, "ce_sum": 0.0} for n in names}

    tags, bins, segments = empty(CATEGORIES), empty(BINS), empty(("think", "action_or_answer"))

    def add(bucket, n, ce):
        bucket["tokens"] += n
        bucket["ce_sum"] += ce

    for record in records:
        for (r, n, _), (reason, action) in zip(record["decisions"], record["segment_ce_sums"], strict=True):
            for flag in pack.tags[r - 1]:
                add(tags[flag], n, reason + action)
            add(bins[BINS[bisect_left((50, 150, 400, 1000, 2048), n)]], n, reason + action)
            add(segments["think"], pack.thought[r - 1], reason)
            add(segments["action_or_answer"], n - pack.thought[r - 1], action)
    for group in (tags, bins, segments):
        for bucket in group.values():
            bucket["token_loss"] = bucket["ce_sum"] / bucket["tokens"] if bucket["tokens"] else None
    return {"categories": tags, "length_bins": bins, "segments": segments}


def record_epoch(root, epoch, model, device, pack, records):
    path = root / "summary.json"
    summary = (
        read_json(path)
        if path.exists()
        else {"identity": read_json(root / "run.json")["identity"], "epochs": []}
    )
    stats = epoch_stats([r for r in records if r["epoch"] == epoch], pack)
    stats["v1_probes"] = probes(model, device)
    model.train()
    summary["epochs"] = [r for r in summary["epochs"] if r["epoch"] < epoch] + [{"epoch": epoch, **stats}]
    save_json(path, summary)


def main():
    from .acceptance import accepted

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--acceptance", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--loss-weighting", choices=MODES, default="token")
    args = parser.parse_args()
    verify_source()
    pack = TrainingPack(args.pack)
    receipt = accepted(args.acceptance, args.model, pack, args.loss_weighting)
    args.run.mkdir(parents=True, exist_ok=True)
    identity = {
        **RECIPE,
        "commit": head(),
        "pack_sha256": pack.release_sha256,
        "acceptance_sha256": digest(args.acceptance / "benchmark.json"),
        "loss_weighting": args.loss_weighting,
        "checkpoint_off_max_tokens": receipt["checkpoint_off_max_tokens"],
    }
    with exclusive(args.run):
        fit(
            fresh(args.model),
            pack,
            args.run,
            identity,
            args.resume,
            backward_update=backward_update,
            epoch_summary=record_epoch,
        )


if __name__ == "__main__":
    main()
