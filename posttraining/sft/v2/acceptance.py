"""CUDA checks run on the same data, model, objective and kernels as training."""

import gc
import gzip
import inspect
import json
import logging
import math
import os
import subprocess
import sys
import time
from bisect import bisect_right
from contextlib import ExitStack, contextmanager
from importlib import metadata
from pathlib import Path
from statistics import median
from unittest.mock import patch

import torch

from posttraining.inference.weights import verify_weights
from posttraining.sft import benchmark
from posttraining.sft.adapter import EOS_IDS, REVISION
from posttraining.sft.checkpoint import load_adapter
from runtime.executor import read_json, save_json

from .data import RELEASE, Pack, digest, exclusive, head, require, verify_source
from .kernels import install_convolutions, install_gated_delta
from .trainer import decision_losses, fresh, optimizer_for, set_recompute

FUNCTIONS = {
    "torch_chunk_gated_delta_rule": "fla",
    "causal_conv1d_fn": "causal_conv1d",
    "torch_recurrent_gated_delta_rule": "fla",
    "causal_conv1d_update": "causal_conv1d",
}


def implementations(*, native_recurrent=None):
    from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

    result = {}
    for name, package in FUNCTIONS.items():
        fn = getattr(qwen, name)
        binding = getattr(fn, "_flockcue_binding", fn)
        code = inspect.getclosurevars(binding).nonlocals
        implementation = code.get("implementation")
        require(
            callable(implementation)
            and implementation.__module__.split(".")[0] == package
            and implementation is not code.get("torch_function"),
            f"Missing optimized {name}: {implementation}",
        )
        result[name] = implementation.__module__ + "." + implementation.__name__
        if binding is not fn:
            entry = fn.__module__ + "." + fn.__qualname__
            if name == "torch_chunk_gated_delta_rule":
                from .gated_delta import (
                    _gated_delta_state,
                    chunk_gated_delta_rule_bwd_dhu,
                )

                result[name] = {
                    "entry": entry,
                    "dense_forward": _gated_delta_state.fn.__module__ + "." + _gated_delta_state.fn.__name__,
                    "reverse_scan": chunk_gated_delta_rule_bwd_dhu.__module__
                    + "."
                    + chunk_gated_delta_rule_bwd_dhu.__name__,
                    "packed_forward": result[name],
                    "triton_f32_default": os.environ["TRITON_F32_DEFAULT"],
                }
            else:
                result[name] += " via " + entry
    if native_recurrent is not None:
        result["torch_recurrent_gated_delta_rule"] = native_recurrent.__module__ + "." + native_recurrent.__name__
    return result


class RejectFallback(logging.Handler):
    def emit(self, record):
        if "falling back to its reference PyTorch implementation" in record.getMessage():
            raise RuntimeError(record.getMessage())


def guard_fallback():
    from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

    if torch.cuda.is_available():
        # Triton reads this setting when specializing FLA's FP32 adjoint.
        os.environ.setdefault("TRITON_F32_DEFAULT", "ieee")
        require(
            os.environ["TRITON_F32_DEFAULT"] == "ieee",
            "FLA FP32 adjoint requires IEEE products",
        )
        install_convolutions(qwen)
        install_gated_delta(qwen)
    logger = logging.getLogger("transformers")
    if not any(isinstance(h, RejectFallback) for h in logger.handlers):
        logger.addHandler(RejectFallback())


def machine():
    guard_fallback()
    require(
        torch.cuda.is_available() and torch.cuda.device_count() == 1 and torch.cuda.is_bf16_supported(),
        "Requires one visible BF16 CUDA GPU",
    )
    hw = benchmark.hardware_info(torch)
    require(
        torch.version.cuda == "12.8"
        and tuple(int(s) for s in torch.__version__.split(".")[:2]) >= (2, 8)
        and metadata.version("transformers") == "5.22.2",
        "Expected cu128, torch >=2.8 and transformers 5.22.2",
    )
    name = hw["gpu"].upper()
    require(
        ("RTX PRO 6000" in name and hw["memory_gib"] > 85) or ("A800" in name and hw["memory_gib"] > 72),
        f"Expected a complete RTX PRO 6000 96GB or A800 80GB: {name}",
    )
    uuid = str(torch.cuda.get_device_properties(0).uuid)
    uuid = "GPU-" + uuid.removeprefix("GPU-")
    query = [
        "nvidia-smi",
        "-i",
        uuid,
        "--query-gpu=name,uuid,driver_version,power.limit",
        "--format=csv,noheader",
    ]
    return {
        **hw,
        "device_uuid": uuid,
        "nvidia_smi": subprocess.check_output(query, text=True).strip(),
        "implementations": implementations(),
        "python": sys.version.split()[0],
    }


def process_pids():
    pids = {os.getpid()}
    status = Path("/proc/self/status")
    if status.is_file():
        for line in status.read_text().splitlines():
            if line.startswith("NSpid:"):
                pids.update(map(int, line.split()[1:]))
    return sorted(pids)


def idle_gpu(hw, allowed=()):
    args = [
        "nvidia-smi",
        "-i",
        hw["device_uuid"],
        "--query-compute-apps=pid",
        "--format=csv,noheader,nounits",
    ]
    lines = subprocess.check_output(args, text=True, timeout=10).splitlines()
    foreign = {int(p.strip()) for p in lines if p.strip()} - set(process_pids()) - set(allowed)
    require(not foreign, f"GPU has other compute clients: {sorted(foreign)}")


@contextmanager
def reference_ops(*, recurrent=False):
    from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

    with ExitStack() as stack:
        names = FUNCTIONS if recurrent else ("torch_chunk_gated_delta_rule", "causal_conv1d_fn")
        calls = dict.fromkeys(names, 0)
        for name in names:
            fn = getattr(qwen, name)
            binding = getattr(fn, "_flockcue_binding", fn)
            ref = inspect.getclosurevars(binding).nonlocals["torch_function"]
            # The native wrapper filters optional kwargs before calling the implementation.
            keys = inspect.signature(ref).parameters

            def call(*args, _ref=ref, _keys=keys, _name=name, **kwargs):
                calls[_name] += 1
                return _ref(*args, **{k: v for k, v in kwargs.items() if k in _keys})

            stack.enter_context(patch.object(qwen, name, call))
        yield calls


def representative(pack):
    seq = pack.sequences
    lengths = [n for n, _ in seq]
    choose = lambda n: min(range(len(seq)), key=lambda i: abs(lengths[i] - n))
    cases = {str(n): choose(n) for n in (8000, 16000, 24000, 33000, 47372)}
    # This bucket certifies <=33000; use the longest sequence on that side.
    cases["33000"] = max((i for i, n in enumerate(lengths) if n <= 33000), key=lengths.__getitem__)
    cases["dense"] = max(range(len(seq)), key=lambda i: sum(b - a for _, a, b in seq[i][1]))
    return cases


def equivalence_indices(pack):
    import random

    seq = pack.sequences
    longest = max(range(len(seq)), key=lambda i: seq[i][0])
    selected = [longest]
    rng = random.Random(123)
    for single, count in ((True, 9), (False, 10)):
        pool = [i for i, (_, s) in enumerate(seq) if (len(s) == 1) == single and i != longest]
        selected.extend(rng.sample(pool, count))
    return selected


def originals(numbers):
    with gzip.open(RELEASE / "train.jsonl.gz", "rb") as f:
        return {n: json.loads(line)["input_ids"] for n, line in enumerate(f, 1) if n in numbers}


def gradient(model, ids, span, loss_fn=decision_losses):
    model.zero_grad(set_to_none=True)
    loss = loss_fn(model, ids, [span])[0]
    loss.backward()
    grads = [p.grad.detach().reshape(-1).float().cpu() for p in model.parameters() if p.requires_grad]
    return float(loss.detach()), torch.cat(grads)


def checked_gradient(model, ids, span, loss_fn=decision_losses):
    finite = []
    observed = set()

    def hook(index):
        def check(module, args, output):
            hidden = output if torch.is_tensor(output) else output[0]
            finite.append(torch.isfinite(hidden.detach()).all())
            observed.add(index)
        return check

    with ExitStack() as stack:
        for i, layer in enumerate(model.model.layers):
            stack.callback(layer.register_forward_hook(hook(i)).remove)
        loss, grads = gradient(model, ids, span, loss_fn)
    require(len(observed) == len(model.model.layers), "Incomplete decoder finite check")
    return loss, grads, bool(torch.stack(finite).all())


def kernel_ok(row):
    return (
        row["finite"]
        and (row["delta"] <= 0.02 or (row["relative_loss_delta"] is not None and row["relative_loss_delta"] <= 0.02))
        and row["cosine"] is not None and 0.97 <= row["cosine"] <= 1.000000000001
        and row["relative_grad_norm_delta"] is not None and row["relative_grad_norm_delta"] <= 0.10
    )


def kernel_row(row, end, candidate, reference):
    loss, grad, hidden_finite = candidate
    ref, other, reference_hidden_finite = reference
    finite = (hidden_finite and reference_hidden_finite and math.isfinite(loss) and math.isfinite(ref)
              and bool(torch.isfinite(grad).all()) and bool(torch.isfinite(other).all()))
    result = {"row": row, "length": end, "finite": finite, "loss": loss if math.isfinite(loss) else None,
              "reference": ref if math.isfinite(ref) else None, "delta": None, "relative_loss_delta": None,
              "cosine": None, "cosine_fp32": None, "grad_norm": None, "reference_grad_norm": None,
              "relative_grad_norm_delta": None}
    if finite:
        delta = abs(loss - ref)
        # The original full-vector FP32 norm reduction can produce a cosine above 1.
        g, h = grad.double(), other.double()
        norm, ref_norm = float(g.norm()), float(h.norm())
        result.update(delta=delta, relative_loss_delta=delta / abs(ref) if ref else (0.0 if not delta else None),
                      grad_norm=norm, reference_grad_norm=ref_norm,
                      relative_grad_norm_delta=abs(norm - ref_norm) / ref_norm if ref_norm else None,
                      cosine=float(torch.dot(g, h) / (norm * ref_norm)) if norm and ref_norm else None,
                      cosine_fp32=float(torch.nn.functional.cosine_similarity(grad, other, dim=0)))
    result["passed"] = kernel_ok(result)
    return result


def layer_audit(work):
    record = read_json(work / "layers-source.json")
    path = work / "layers.json"
    require(record["sha256"] == digest(path), "Layer isolation audit hash differs")
    audit = read_json(path)
    require(audit["row"] == 3329 and audit["length"] == 8470 and len(audit["linear_layers"]) == 18
            and len(audit["block_outputs"]) == 24, "Incomplete row 3329 layer isolation audit")
    return record


def numerics(model, pack, work):
    rows = [s for _, spans in pack.sequences for s in spans]
    selected = [min(rows, key=lambda s: abs(s[2] - n)) for n in (8000, 20000, 31000, 47372)]
    picks = equivalence_indices(pack)
    raw = originals({r for r, _, _ in selected} | {r for i in picks for r, _, _ in pack.sequences[i][1]})
    result = []
    set_recompute(model, True)
    for span in selected:
        r, start, end = span
        ids = torch.tensor([raw[r]], device="cuda")
        candidate = checked_gradient(model, ids, span)
        with reference_ops():
            reference = checked_gradient(model, ids, span)
        result.append(kernel_row(r, end, candidate, reference))
        del candidate, reference
        save_json(work / "kernel-rows.json", result)
    failed = [item for item in result if not item["passed"]]
    require(
        not failed,
        f"Kernel comparison failed on {len(failed)}/4 registered rows: {failed}",
    )
    differences = []
    with torch.no_grad():
        for i in picks:
            _, spans = pack.sequences[i]
            losses = decision_losses(model, pack.ids(i, "cuda"), spans).tolist()
            for (r, start, end), v in zip(spans, losses, strict=True):
                original = torch.tensor([raw[r]], device="cuda")
                ref = decision_losses(model, original, [(r, start, end)]).item()
                delta = abs(v - ref)
                differences.append({"sequence": i, "row": r, "delta": delta})
                if not delta <= 0.001:
                    save_json(work / "prefix-failure.json", differences)
                require(delta <= 0.001, f"Prefix loss differs at row {r}: {delta}")
    return {
        "kernels": result,
        "layer_audit": layer_audit(work),
        "prefix_equivalence": differences,
        "sample_sequences": picks,
    }


def trace(model, pack, *, loss_fn=decision_losses, sequence=None):
    i = representative(pack)["8000"] if sequence is None else sequence
    # Record the actual model backward, including the SDPA operator and both custom kernels.
    require(model.config.head_dim == 256, "Unexpected attention head dimension")
    with torch.profiler.profile(
        activities=[
            torch.profiler.ProfilerActivity.CPU,
            torch.profiler.ProfilerActivity.CUDA,
        ]
    ) as prof:
        loss = loss_fn(model, pack.ids(i, "cuda"), pack.sequences[i][1]).mean()
        loss.backward()
        torch.cuda.synchronize()
    names = sorted({event.name for event in prof.events()})
    backward = [n for n in names if n.startswith("aten::_scaled_dot_product_") and "backward" in n]
    if (
        not backward
        and "aten::_scaled_dot_product_attention_math" in names
        and any("BmmBackward" in n for n in names)
    ):
        backward = ["aten::_scaled_dot_product_attention_math", "BmmBackward"]
    conv = [
        n for n in names if "causal_conv1d" in n.lower() and any(s in n.lower() for s in ("bwd", "backward"))
    ]
    delta = [
        n
        for n in names
        if any(s in n.lower() for s in ("gateddelta", "gated_delta", "chunk_bwd"))
        and any(s in n.lower() for s in ("bwd", "backward"))
    ]
    forward_scan = [n for n in names if "_gated_delta_state" in n]
    reverse_scan = [n for n in names if "chunk_gated_delta_rule_bwd_kernel_dhu" in n]
    require(
        forward_scan and reverse_scan,
        f"Missing dense Triton forward or FLA adjoint: {forward_scan, reverse_scan}",
    )
    require(
        backward and conv and delta,
        f"Expected SDPA, causal convolution and gated-delta backward: {backward, conv, delta}",
    )
    return {
        "head_dim": 256,
        "sdpa_forward": [n for n in names if n.startswith("aten::_scaled_dot_product_") and "backward" not in n],
        "sdpa_backward": backward,
        "conv_backward": conv,
        "delta_backward": delta,
        "state_forward": forward_scan,
        "state_backward": reverse_scan,
    }


def timed_case(model_path, pack, i, enabled):
    model = fresh(model_path)
    set_recompute(model, enabled)
    optimizer = optimizer_for(model, True)
    ids = pack.ids(i, "cuda")
    _, spans = pack.sequences[i]
    times, peaks, losses = [], [], []
    for step in range(4):
        optimizer.zero_grad(set_to_none=True)
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
        start = time.perf_counter()
        values = decision_losses(model, ids, spans)
        values.mean().backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
        optimizer.step()
        torch.cuda.synchronize()
        times.append(time.perf_counter() - start)
        peaks.append(torch.cuda.max_memory_reserved() / 2**30)
        losses.append(values.detach().float().cpu().tolist())
    return {
        "status": "ok",
        "sequence": i,
        "length": ids.shape[1],
        "median_seconds": median(times[1:]),
        "seconds": times,
        "peak_gib": max(peaks),
        "losses": losses,
    }


def choose_policy(cases, measurements, limit, sequences):
    def fits(k, mode):
        row = measurements[k][mode]
        return row["status"] == "ok" and row["peak_gib"] <= limit

    def compatible(k):
        a, b = measurements[k]["on"], measurements[k]["off"]
        return (
            fits(k, "off")
            and a["status"] == "ok"
            and max(abs(x - y) for x, y in zip(a["losses"][0], b["losses"][0], strict=True)) <= 1e-4
        )

    # Each comparison starts from identical weights. Warmup/optimizer drift is excluded.
    regular = all(compatible(k) for k in ("8000", "16000", "24000", "33000", "dense"))
    threshold = 47372 if regular and compatible("47372") else (33000 if regular else 0)
    for k, i in cases.items():
        require(
            fits(k, "off" if sequences[i][0] <= threshold else "on"),
            f"Chosen policy exceeds headroom at {k}",
        )

    def seconds(length):
        mode = "off" if length <= threshold else "on"
        points = sorted(
            (sequences[cases[k]][0], measurements[k][mode]["median_seconds"])
            for k in ("8000", "16000", "24000", "33000", "47372")
            if measurements[k][mode]["status"] == "ok"
        )
        right = max(1, min(len(points) - 1, bisect_right([x for x, _ in points], length)))
        (x, a), (y, b) = points[right - 1 : right + 1]
        return a + (b - a) * (length - x) / (y - x)

    return threshold, sum(seconds(n) for n, _ in sequences)


def acceptance(root, model_path):
    with exclusive(root):
        verify_source()
        pack = Pack(root)
        final = root / "benchmark.json"
        require(
            not final.exists(), "Acceptance already recorded; use a new run for a different environment"
        )
        work = root / "gpu-checks"
        work.mkdir(exist_ok=True)
        layer_audit(work)
        hw = machine()
        idle_gpu(hw)
        fingerprint = verify_weights(model_path)
        env = {"commit": head(), "machine": hw, "model_manifest_sha256": fingerprint}
        save_json(root / "environment.json", env)
        model = fresh(model_path)
        set_recompute(model, True)
        trace_result = trace(model, pack)
        save_json(work / "operators.json", trace_result)
        match = numerics(model, pack, work)
        save_json(work / "numerics.json", match)
        del model
        gc.collect()
        torch.cuda.empty_cache()
        cases = representative(pack)
        measurements = {}
        for name, i in cases.items():
            measurements[name] = {}
            for mode in ("on", "off"):
                try:
                    measure = timed_case(model_path, pack, i, mode == "on")
                except torch.cuda.OutOfMemoryError:
                    measure = {"status": "oom", "sequence": i, "mode": mode}
                gc.collect()
                torch.cuda.empty_cache()
                measurements[name][mode] = measure
                save_json(work / "timings.json", measurements)
        limit = 85 if "RTX PRO 6000" in hw["gpu"].upper() else 0.9 * hw["memory_gib"]
        off, seconds = choose_policy(cases, measurements, limit, pack.sequences)
        # Exercise the exact changing mode on one model without updating its weights.
        model = fresh(model_path)
        dynamic = []
        for i in dict.fromkeys([cases["33000"], cases["47372"], cases["dense"]]):
            ids = pack.ids(i, "cuda")
            spans = pack.sequences[i][1]
            compare = []
            for enabled in (True, pack.sequences[i][0] > off):
                set_recompute(model, enabled)
                model.zero_grad(set_to_none=True)
                values = decision_losses(model, ids, spans)
                values.mean().backward()
                compare.append(values.detach().cpu())
            diff = (compare[0] - compare[1]).abs().max().item()
            require(diff <= 1e-4, f"Dynamic checkpoint loss: {diff}")
            dynamic.append({"sequence": i, "delta": diff})
        report = {
            "passed": seconds <= 8 * 3600,
            "commit": head(),
            "merge": digest(root / "merge/manifest.json"),
            "environment": digest(root / "environment.json"),
            "operators": trace_result,
            "numerics": match,
            "checkpoint_off_max_tokens": off,
            "dynamic": dynamic,
            "memory_limit_gib": limit,
            "estimated_epoch_seconds": seconds,
            "timings": measurements,
        }
        save_json(final, report)
        require(report["passed"], f"Estimated epoch exceeds 8 hours: {seconds / 3600:.2f} h")
        return report


def comparable(machine_info):
    # Identically configured cards may have different serial numbers after a rental restart.
    gpu = dict(machine_info)
    gpu.pop("device_uuid")
    gpu["nvidia_smi"] = [v.strip() for i, v in enumerate(gpu["nvidia_smi"].split(",")) if i != 1]
    return gpu


def accepted(root, model_path, pack):
    verify_source()
    report = read_json(root / "benchmark.json")
    env = read_json(root / "environment.json")
    require(
        report["passed"] is True
        and report["commit"] == head() == env["commit"]
        and report["environment"] == digest(root / "environment.json")
        and report["merge"] == digest(root / "merge/manifest.json")
        and report["estimated_epoch_seconds"] <= 28800
        and comparable(env["machine"]) == comparable(machine())
        and env["model_manifest_sha256"] == verify_weights(model_path),
        "GPU acceptance identity differs",
    )
    work = root / "gpu-checks"
    require(
        all(
            report[k] == read_json(work / f"{filename}.json")
            for k, filename in (
                ("operators", "operators"),
                ("numerics", "numerics"),
                ("timings", "timings"),
            )
        ),
        "GPU receipt differs from measurements",
    )
    cases = representative(pack)
    threshold, seconds = choose_policy(cases, report["timings"], report["memory_limit_gib"], pack.sequences)
    require(
        report["checkpoint_off_max_tokens"] == threshold and report["estimated_epoch_seconds"] == seconds,
        "GPU scheduling decision differs from evidence",
    )
    numbers = report["numerics"]
    require(
        numbers["sample_sequences"] == equivalence_indices(pack)
        and len(numbers["kernels"]) == 4
        and all(r["passed"] and kernel_ok(r) for r in numbers["kernels"])
        and numbers["layer_audit"] == layer_audit(work)
        and [(r["sequence"], r["row"]) for r in numbers["prefix_equivalence"]]
        == [(i, row) for i in numbers["sample_sequences"] for row, _, _ in pack.sequences[i][1]]
        and all(0 <= r["delta"] <= 0.001 for r in numbers["prefix_equivalence"])
        and report["operators"]["sdpa_backward"]
        and report["operators"]["conv_backward"]
        and report["operators"]["delta_backward"]
        and report["operators"]["state_forward"]
        and report["operators"]["state_backward"]
        and len(report["dynamic"]) == 3
        and all(0 <= r["delta"] <= 1e-4 for r in report["dynamic"]),
        "Incomplete GPU numerical evidence",
    )
    return report


def merge_lora(model, scale):
    from torch import nn

    layers = [
        (name, layer)
        for name, layer in model.named_modules()
        if hasattr(layer, "lora_A") and hasattr(layer, "lora_B")
    ]
    require(layers, "Expected LoRA projections")
    with torch.no_grad():
        for name, layer in layers:
            base = layer.base
            require(isinstance(base, nn.Linear), "Expected linear LoRA projection")
            base.weight.copy_(
                base.weight.float().addmm(layer.lora_B.float(), layer.lora_A.float(), alpha=scale)
            )
            parent, _, leaf = name.rpartition(".")
            setattr(model.get_submodule(parent), leaf, base)
    return len(layers)


def merge_check(root, model_path, arm, pack):
    model = benchmark.load_text_model(model_path).eval()
    cfg = load_adapter(model, root / arm, REVISION)
    i = representative(pack)["8000"]
    start = pack.sequences[i][1][0][1]
    ids = pack.ids(i, "cuda")[:, :start]

    def observe():
        with torch.inference_mode():
            logits = model(input_ids=ids, use_cache=False, logits_to_keep=1).logits[0, -1].float().cpu()
            out = model.generate(
                input_ids=ids,
                do_sample=False,
                max_new_tokens=16,
                eos_token_id=sorted(EOS_IDS),
                pad_token_id=model.generation_config.pad_token_id,
            )
        return logits, out[0, ids.shape[1] :].tolist()

    before, tokens = observe()
    count = merge_lora(model, cfg["alpha"] / cfg["rank"])
    after, merged = observe()
    diff = before - after
    max_abs = diff.abs().max().item()
    relative = (diff.norm() / before.norm().clamp_min(1e-12)).item()
    report = {
        "commit": head(),
        "weights": cfg["weights_sha256"],
        "projection_count": count,
        "sequence": i,
        "logits_max_abs": max_abs,
        "logits_relative_l2": relative,
        "greedy": tokens,
        "merged_greedy": merged,
        "passed": count == 114 and max_abs <= 0.5 and relative <= 0.01 and tokens == merged,
    }
    path = root / "validation/merge-check.json"
    checks = read_json(path) if path.exists() else {}
    checks[arm] = report
    save_json(path, checks)
    require(report["passed"], f"Inference LoRA merge check failed at {arm}")
    return report
