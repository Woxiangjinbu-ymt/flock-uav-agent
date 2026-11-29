"""Replay the first divergent v2 draw and intervene on each Qwen linear-attention operator."""
import argparse
from contextlib import ExitStack, contextmanager
import itertools
from pathlib import Path
from unittest.mock import patch

import torch
from safetensors.torch import save_file
from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

from posttraining.inference import SAMPLING
from posttraining.inference.server import Student
from posttraining.sft import adapter
from posttraining.sft.v2 import acceptance
from posttraining.sft.v2.data import digest, exclusive, head, require, run_directory, verify_source
from posttraining.sft.v2.decode_audit import PACK, WEIGHTS, difference, read_samples
from runtime.executor import read_json, save_json


PRIOR = "f8b4630472fbabe24a0d85bad0895acdcee19bffb5a4713ab9fe6767f8c2b6c9"
TASK = "4e811099"
OPS = ("causal_conv1d_fn", "torch_chunk_gated_delta_rule",
       "causal_conv1d_update", "torch_recurrent_gated_delta_rule")


@contextmanager
def mixed_ops(mask):
    optimized = {k: getattr(qwen, k) for k in OPS}
    with acceptance.reference_ops(recurrent=True):
        reference = {k: getattr(qwen, k) for k in OPS}
    counts = dict.fromkeys(OPS, 0)
    with ExitStack() as stack:
        for name, bit in zip(OPS, mask, strict=True):
            chosen = (reference if bit == "1" else optimized)[name]

            def dispatch(*args, _name=name, _fn=chosen, **kwargs):
                counts[_name] += 1
                return _fn(*args, **kwargs)

            stack.enter_context(patch.object(qwen, name, dispatch))
        yield counts


@torch.inference_mode()
def replay(model, row, prefix, mask):
    prompt = torch.tensor([row["input_ids"]], dtype=torch.long, device=model.device)
    raw_logits, draws, capture = [], [], {}
    draw = torch.multinomial
    step = len(prefix) + 1

    def observe(module, args, result):
        raw_logits.append(result.logits[0, -1].detach().to("cpu", copy=True))

    def draw_and_condition(probs, *args, **kwargs):
        index = len(draws)
        require(len(raw_logits) == index + 1 and probs.shape == (1, raw_logits[index].numel()),
                "Unexpected draw outside a cached decoding step")
        if index == len(prefix):
            capture["probs"] = probs[0].detach().to("cpu", copy=True)
            capture["rng"] = (torch.cuda.get_rng_state(model.device) if probs.is_cuda else torch.get_rng_state()).clone()
        # Draw normally even on forced steps, so draw 51 sees the original sampling RNG stream.
        actual = draw(probs, *args, **kwargs)
        draws.append(actual.item())
        return torch.full_like(actual, prefix[index]) if index < len(prefix) else actual

    torch.manual_seed(row["seed"])
    with mixed_ops(mask) as counts, model.register_forward_hook(observe), patch.object(torch, "multinomial", draw_and_condition):
        sequence = model.generate(input_ids=prompt, attention_mask=torch.ones_like(prompt), **SAMPLING,
                                  do_sample=True, use_cache=True, max_new_tokens=step,
                                  eos_token_id=sorted(adapter.EOS_IDS), pad_token_id=model.generation_config.pad_token_id)
    require(sequence[0, prompt.shape[1]:].tolist() == [*prefix, draws[-1]] and len(draws) == step,
            "Conditioned prefix or draw count differs")
    require(all(counts.values()) and all(torch.isfinite(x).all() for x in raw_logits), "Missing calls or invalid logits")
    probs = capture["probs"]
    require(torch.isfinite(probs).all() and probs.min() >= 0 and abs(probs.double().sum().item() - 1) < 1e-5,
            "Invalid sampling probabilities")
    capture["logits"] = raw_logits[-1]
    return capture, raw_logits, draws, counts


def run(args, out):
    verify_source()
    require(digest(args.audit / "result.json") == PRIOR, "Unexpected parent audit")
    prior = read_json(args.audit / "result.json")
    require(digest(args.audit / "plan.json") == prior["plan_sha256"], "Parent configuration changed")
    parent = read_json(args.audit / "plan.json")
    row = next(r for r in read_samples(args.inputs) if r["task"] == TASK)
    old = next(r for r in prior["samples"] if r["task"] == TASK)["original_seed"]
    step = old["first_difference_step"]
    prefix = old["optimized_ids"][:step-1]
    require(step == 51 and prefix == old["reference_ids"][:50] == row["archived_generated_ids"][:50],
            "Original common prefix differs")
    expected = {"0000": old["optimized_ids"][:step], "1111": old["reference_ids"][:step]}
    require(digest(args.adapter / "adapter.safetensors") == WEIGHTS, "Adapter checksum differs")
    hw = acceptance.machine()
    acceptance.idle_gpu(hw)
    require(hw == parent["hardware"], "Hardware or library implementations differ from parent audit")
    student = Student(args.model, args.adapter, out / "requests.jsonl", 49152, 2048, v2=True, unmerged=True)
    require(student.fingerprint == WEIGHTS, "Loaded adapter differs")
    require(not (out / "plan.json").exists(), "Preserve existing attribution run")
    masks = list(dict.fromkeys(["0000", "1111", "1100", "0011", *map("".join, itertools.product("01", repeat=4))]))
    plan = {"commit": head(), "prior_sha256": PRIOR, "pack_sha256": PACK, "hardware": hw, "provider": student.info,
            "task": TASK, "seed": row["seed"], "input_ids_sha256": row["input_ids_sha256"],
            "prompt_tokens": row["prompt_tokens"], "fixed_prefix": prefix, "step": step, "masks": masks,
            "mask_order": OPS, "mask_values": {"0": "optimized", "1": "native PyTorch"},
            "sampler": "capture actual torch.multinomial input, consume every original draw, then condition steps 1-50"}
    save_json(out / "plan.json", plan)
    result = {"status": "running", "plan_sha256": digest(out / "plan.json"), "conditions": {}}
    tensors, baseline, native = {}, None, None
    for mask in masks:
        values, logits, draws, counts = replay(student.engine.model, row, prefix, mask)
        if mask in expected:
            require(draws == expected[mask], f"Natural {mask} draws differ from original trajectory")
        if mask == "0000":
            baseline = logits
            tensors["rng_before_draw51"] = values["rng"]
        if mask == "1111":
            native = logits
        require(torch.equal(values["rng"], tensors["rng_before_draw51"]), "RNG differs before draw 51")
        for kind in ("logits", "probs"):
            tensors[f"{mask}.{kind}"] = values[kind]
        ids = values["probs"].nonzero().flatten().tolist()
        support = [{"id": i, "text": student.tokenizer.decode([i]), "logit": values["logits"][i].item(),
                    "prob": values["probs"][i].item()} for i in ids]
        cell = {"draw": draws[-1], "natural_draws_before_51_different": sum(a != b for a,b in zip(draws[:-1], prefix, strict=True)),
                "raw_logit_dtype": str(values["logits"].dtype), "probability_dtype": str(values["probs"].dtype),
                "first_logit_difference_vs_optimized": next((i for i,(x,y) in enumerate(zip(logits, baseline, strict=True), 1)
                                                             if not torch.equal(x,y)), None),
                "operator_calls": counts, "support": sorted(support, key=lambda x:-x["prob"])}
        if native is not None:
            cell["first_logit_difference_vs_native"] = next((i for i,(x,y) in enumerate(zip(logits, native, strict=True), 1)
                                                            if not torch.equal(x,y)), None)
        if mask == "1111":
            result["conditions"]["0000"]["first_logit_difference_vs_native"] = cell["first_logit_difference_vs_optimized"]
        result["conditions"][mask] = cell
        save_json(out / "result.json", result)
        print(mask, draws[-1], len(ids), flush=True)
    for mask, cell in result["conditions"].items():
        x, ref = tensors[f"{mask}.logits"], tensors["1111.logits"]
        cell["vs_native_logits"] = difference(x, ref)
        cell["vs_native_probability_tv"] = (tensors[f"{mask}.probs"].double()-tensors["1111.probs"].double()).abs().sum().item()/2
    save_file(tensors, str(out / "step51.safetensors"))
    result.update(status="complete", tensors_sha256=digest(out / "step51.safetensors"))
    save_json(out / "result.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("audit", "inputs", "model", "adapter", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    out = run_directory(args.out)
    with exclusive(out):
        run(args, out)
