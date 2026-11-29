"""Decision-weighted training on strict-prefix sequences."""

import json
import math
import os
import time
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory

import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint

from posttraining.sft import benchmark
from posttraining.sft.adapter import REVISION
from posttraining.sft.checkpoint import CONFIG, WEIGHTS, save_adapter
from posttraining.sft.train import digest, learning_rate, now, read_release
from runtime.executor import read_json, save_json

from .data import ROOT, Pack, exclusive, head, require, updates


def decision_losses(model, ids, spans):
    hidden = model.model(input_ids=ids, use_cache=False, return_dict=True).last_hidden_state[0]

    def cross_entropy(states, target):
        return F.cross_entropy(model.lm_head(states).float(), target, reduction="sum")

    losses = []
    for _, start, end in spans:
        parts = []
        for lo in range(start, end, 512):
            hi = min(lo + 512, end)
            arguments = hidden[lo - 1 : hi - 1], ids[0, lo:hi]
            if torch.is_grad_enabled():
                # Recompute only the frozen vocabulary projection to bound saved logits.
                parts.append(
                    checkpoint(cross_entropy, *arguments, use_reentrant=False, preserve_rng_state=False)
                )
            else:
                parts.append(cross_entropy(*arguments))
        losses.append(torch.stack(parts).sum() / (end - start))
    return torch.stack(losses)


def set_recompute(model, enabled):
    if model.is_gradient_checkpointing != enabled:
        if enabled:
            model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        else:
            model.gradient_checkpointing_disable()


def fresh(model_path):
    torch.manual_seed(123)
    model = benchmark.load_text_model(model_path)
    counts, _ = benchmark.attach_lora(model, 16, 32)
    require(sum(counts.values()) == 114, "LoRA projection coverage differs")
    model.train()
    return model


def optimizer_for(model, cuda):
    return torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=1e-4,
        betas=(0.9, 0.999),
        eps=1e-8,
        weight_decay=0.01,
        fused=cuda,
    )


def halt_reason(losses, norms):
    if not math.isfinite(losses[-1]) or not math.isfinite(norms[-1]):
        return "nonfinite loss or gradient"
    if len(norms) >= 20 and min(norms[-20:]) > 10:
        return "20 consecutive pre-clip norms above 10"
    if len(losses) > 200:
        rolling = [fmean(losses[i - 200 : i]) for i in range(200, len(losses) + 1)]
        if rolling[-1] > 1.2 * min(rolling):
            return "200-update mean loss more than 20% above minimum"
    return None


def category_losses(records, tags):
    totals = {}
    for record in records:
        for row, tokens, loss in record["decisions"]:
            for key in tags[row - 1]:
                value = totals.setdefault(key, [0, 0, 0.0])
                value[0] += 1
                value[1] += tokens
                value[2] += tokens * loss
    return {k: {"decisions": n, "supervised_tokens": t, "loss": s / t} for k, (n, t, s) in totals.items()}


def snapshot(root, label, model, rank=16, alpha=32):
    target = root / label
    with TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp) / "export"
        cfg = save_adapter(model, staged, rank, alpha, REVISION)
        if target.exists():
            existing = read_json(target / CONFIG)
            existing.setdefault("target_scope", "attn")
            require(
                existing == cfg and digest(target / WEIGHTS) == cfg["weights_sha256"],
                f"Existing export differs: {target}",
            )
        else:
            if label == "epoch-0.5":
                for path in staged.iterdir():
                    path.chmod(0o444)
            staged.rename(target)
    return cfg


def save_state(path, state):
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        torch.save(state, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def decision_update(model, pack, group, identity, device, spans):
    values = []
    for i in group:
        length, ranges = pack.sequences[i]
        set_recompute(model, length > identity["checkpoint_off_max_tokens"])
        per_decision = decision_losses(model, pack.ids(i, device), ranges)
        (per_decision.sum() / len(spans)).backward()
        values.append(per_decision.detach())
    losses = torch.cat(values).float().cpu().tolist()
    return losses, fmean(losses), {}


def fit(model, pack, root, identity, resume, device="cuda", checkpoint_every=50, *,
        backward_update=decision_update, epoch_summary=None):
    params = {k: p for k, p in model.named_parameters() if p.requires_grad}
    require(
        params
        and all(k.endswith((".lora_A", ".lora_B")) and p.dtype == torch.float32 for k, p in params.items()),
        "Only FP32 adapters may train",
    )
    optimizer = optimizer_for(model, device == "cuda")
    epochs = identity.get("epochs", 2)
    minimum = identity.get("min_decisions_per_update", 16)
    groups = [list(updates(pack.sequences, e, minimum)) for e in range(epochs)]
    if identity.get("merge_short_tail", False):
        for batches in groups:
            if len(batches) > 1 and sum(len(pack.sequences[i][1]) for i in batches[-1]) < minimum:
                tail = batches.pop()
                batches[-1].extend(tail)
    total = sum(map(len, groups))
    cumulative = 0
    half_distances = []
    for group in groups[0]:
        cumulative += len(group)
        half_distances.append(abs(cumulative - len(pack.sequences) / 2))
    half = half_distances.index(min(half_distances)) + 1
    labels = {half: "epoch-0.5"}
    completed = 0
    for e, batches in enumerate(groups, 1):
        completed += len(batches)
        labels[completed] = f"epoch-{e}"
    plan = [(e, group) for e, epoch_groups in enumerate(groups, 1) for group in epoch_groups]
    state_path = root / "checkpoint.pt"
    run_path = root / "run.json"
    if resume:
        require(read_json(run_path)["identity"] == identity, "Resume identity changed")
    else:
        require(not run_path.exists() and not state_path.exists(), "Existing run requires --resume")
        save_json(
            run_path,
            {
                "identity": identity,
                "started_at": now(),
                "updates_per_epoch": list(map(len, groups)),
                "half_epoch_update": half,
                "warmup_updates": math.ceil(0.03 * total),
            },
        )
    records = []
    if resume and state_path.exists():
        state = torch.load(state_path, map_location="cpu", weights_only=True)
        require(
            state["identity"] == identity and state["weights"].keys() == params.keys(),
            "Checkpoint identity",
        )
        records = state["records"]
        require(
            len(records) <= total
            and all(
                r["update"] == i and r["sequences"] == plan[i - 1][1] for i, r in enumerate(records, 1)
            ),
            "Checkpoint schedule",
        )
        with torch.no_grad():
            for name, p in params.items():
                value = state["weights"][name]
                require(
                    value.shape == p.shape
                    and value.dtype == p.dtype
                    and torch.isfinite(value).all().item(),
                    f"Invalid saved adapter tensor {name}",
                )
                p.copy_(value)
        optimizer.load_state_dict(state["optimizer"])
        torch.set_rng_state(state["rng"])
        if device == "cuda":
            torch.cuda.set_rng_state(state["cuda_rng"])
    if (root / "stopped.json").exists():
        raise RuntimeError(f"Training stop condition recorded at {root / 'stopped.json'}")
    log_path = root / "steps.jsonl"
    tmp = log_path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in records))
    tmp.replace(log_path)
    with log_path.open("a", buffering=1) as log:
        for update, (epoch, group) in enumerate(plan, 1):
            if update <= len(records):
                continue
            wall_start = time.time()
            started = time.perf_counter()
            lr = learning_rate(update, total, 1e-4, 1e-5, min(total - 1, math.ceil(0.03 * total)), "cosine")
            for pg in optimizer.param_groups:
                pg["lr"] = lr
            optimizer.zero_grad(set_to_none=True)
            if device == "cuda":
                torch.cuda.reset_peak_memory_stats()
            spans = [span for i in group for span in pack.sequences[i][1]]
            losses, loss, extra = backward_update(model, pack, group, identity, device, spans)
            norm = float(torch.nn.utils.clip_grad_norm_(list(params.values()), 1.0))
            reason = halt_reason(
                [r["loss"] for r in records] + [loss], [r["grad_norm"] for r in records] + [norm]
            )
            if reason:
                save_json(
                    root / "stopped.json",
                    {
                        "update": update,
                        "reason": reason,
                        "sequences": group,
                        "loss": str(loss),
                        "grad_norm": str(norm),
                    },
                )
                save_state(
                    root / "stopped.pt",
                    {
                        "identity": identity,
                        "records": records,
                        "optimizer": optimizer.state_dict(),
                        "weights": {k: p.detach().cpu() for k, p in params.items()},
                        "attempted_losses": losses,
                        "attempted_grad_norm": norm,
                    },
                )
                raise FloatingPointError(reason)
            optimizer.step()
            if device == "cuda":
                torch.cuda.synchronize()
            record = {
                "update": update,
                "epoch": epoch,
                **extra,
                "sequences": group,
                "sequence_count": len(group),
                "decision_count": len(spans),
                "loss": loss,
                "learning_rate": lr,
                "grad_norm": norm,
                "decisions": [
                    [row, end - start, v] for (row, start, end), v in zip(spans, losses, strict=True)
                ],
                "started_unix": wall_start,
                "finished_unix": time.time(),
                "seconds": time.perf_counter() - started,
                "peak_reserved_gib": torch.cuda.max_memory_reserved() / 2**30 if device == "cuda" else 0,
                "peak_allocated_gib": torch.cuda.max_memory_allocated() / 2**30 if device == "cuda" else 0,
            }
            records.append(record)
            log.write(json.dumps(record) + "\n")
            label = labels.get(update)
            if label:
                snapshot(root, label, model, identity.get("rank", 16), identity.get("alpha", 32))
                if epoch_summary and label != "epoch-0.5":
                    epoch_summary(root, epoch, model, device, pack, records)
            if label or update == 1 or update % checkpoint_every == 0:
                save_state(
                    state_path,
                    {
                        "identity": identity,
                        "records": records,
                        "optimizer": optimizer.state_dict(),
                        "weights": {k: p.detach().cpu() for k, p in params.items()},
                        "rng": torch.get_rng_state(),
                        "cuda_rng": torch.cuda.get_rng_state() if device == "cuda" else None,
                    },
                )
            save_json(
                root / "progress.json",
                {"status": "running", "update": update, "total": total, "loss": loss, "at": now()},
            )
    return {
        "updates": total,
        "epochs": [
            {
                "epoch": e,
                "wall_seconds_first_to_last_update": max(
                    r["finished_unix"] for r in records if r["epoch"] == e
                )
                - min(r["started_unix"] for r in records if r["epoch"] == e),
                "training_seconds": sum(r["seconds"] for r in records if r["epoch"] == e),
                "category_losses": category_losses([r for r in records if r["epoch"] == e], pack.tags),
            }
            for e in range(1, epochs + 1)
        ],
    }


def probes(model, device):
    parent = read_json(ROOT / "datasets/results/sft/continuation/parent-probes.json")["groups"][
        "original_training_probes"
    ]
    expected = {r["sha256"] for r in parent["rows"]}
    items = read_release(torch, ROOT / "datasets/sft/qwen35-2b-first-pass/train.jsonl.gz", REVISION)[0]
    results = []
    model.eval()
    with torch.no_grad():
        for ids, start, ref in items:
            if ref["train_row_sha256"] in expected:
                v = decision_losses(model, ids.to(device, dtype=torch.long)[None], [(0, start, len(ids))])
                results.append(
                    {"sha256": ref["train_row_sha256"], "tokens": len(ids) - start, "loss": v.item()}
                )
    require(len(results) == len(expected) == 12, "Missing v1 probes")
    return {
        "rows": results,
        "loss": sum(r["tokens"] * r["loss"] for r in results) / sum(r["tokens"] for r in results),
    }


def train(root, model_path, resume):
    from runtime.student_validation_v2 import verified_base

    from .acceptance import accepted, idle_gpu, machine

    with exclusive(root):
        pack = Pack(root)
        receipt = accepted(root, model_path, pack)
        idle_gpu(machine())
        baseline = verified_base(root)
        identity = {
            "commit": head(),
            "merge_sha256": digest(root / "merge/manifest.json"),
            "benchmark_sha256": digest(root / "benchmark.json"),
            "base_report_sha256": baseline,
            "base_revision": REVISION,
            "rank": 16,
            "alpha": 32,
            "base_dtype": "bfloat16",
            "adapter_dtype": "float32",
            "optimizer": "fused AdamW",
            "betas": [0.9, 0.999],
            "eps": 1e-8,
            "weight_decay": 0.01,
            "epochs": 2,
            "seeds": [123, 124],
            "min_decisions_per_update": 16,
            "gradient_clip": 1.0,
            "lr_peak": 1e-4,
            "lr_floor": 1e-5,
            "warmup": 0.03,
            "schedule": "cosine",
            "vocab_projection_chunk": 512,
            "checkpoint_off_max_tokens": receipt["checkpoint_off_max_tokens"],
        }
        model = fresh(model_path)
        try:
            summary = fit(model, pack, root, identity, resume)
            adapters = {}
            for arm in ("epoch-0.5", "epoch-1", "epoch-2"):
                cfg = read_json(root / arm / CONFIG)
                require(cfg["weights_sha256"] == digest(root / arm / WEIGHTS), "Exported weights differ")
                adapters[arm] = cfg
            summary.update(
                commit=head(), adapters=adapters, v1_probes=probes(model, "cuda"), finished_at=now()
            )
            save_json(root / "summary.json", summary)
            save_json(root / "progress.json", {"status": "completed", "updates": summary["updates"]})
        except Exception as error:
            save_json(
                root / "progress.json",
                {
                    "status": "stopped" if (root / "stopped.json").exists() else "failed",
                    "error": repr(error),
                    "at": now(),
                },
            )
            raise
