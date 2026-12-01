"""One group-relative optimizer step on complete, independently scored training rollouts."""

import hashlib
import json
import math
from pathlib import Path

import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint

from posttraining.sft.v2.data import require
from posttraining.sft.v2.trainer import set_recompute

TEMPERATURE = 0.6
BETA = 0.02
CLIP = 0.2
GROUP = 4


def advantages(rewards):
    require(
        len(rewards) == GROUP and all(r in (0, 1) for r in rewards),
        "Expected four binary rewards",
    )
    mean = sum(rewards) / GROUP
    scale = math.sqrt(sum((r - mean) ** 2 for r in rewards) / GROUP)
    return [(r - mean) / (scale + 1e-8) if scale else 0.0 for r in rewards]


def decisions(path, lease, task):
    with Path(path).open() as stream:
        for line in stream:
            event = json.loads(line)
            require(
                event["lease"] == lease and event["task_id"] == task,
                "Rollout lease/task mismatch",
            )
            require(
                event["status"] < 500
                and event.get("stop_reason") != "input_prefix_mismatch",
                "Infrastructure failure during sampling",
            )
            if "input_ids_sha256" in event:
                require(
                    event["input_ids_sha256"] == event["expected_input_ids_sha256"],
                    "Harness prefix mismatch",
                )
            tokens = event.get("generated_ids", [])
            if not tokens:
                continue
            prompt = event["prompt_ids"]
            token_hash = hashlib.sha256(
                json.dumps(prompt, separators=(",", ":")).encode()
            ).hexdigest()
            require(
                token_hash == event["input_ids_sha256"]
                and len(prompt) == event["prompt_tokens"],
                "Replay prefix changed",
            )
            old = event["sample_logprobs"]
            require(
                len(old) == len(tokens)
                and all(math.isfinite(x) and x <= 1e-5 for x in old),
                "Missing sampled-token log probabilities",
            )
            yield prompt, tokens, old


def action_logps(model, ids, start, *, temperature=TEMPERATURE, presence_penalty=1.5):
    states = model.model(input_ids=ids, use_cache=False, return_dict=True).last_hidden_state[0]
    tokens = ids[0, start:]
    positions = torch.arange(len(tokens), device=ids.device)
    seen = positions.new_full((model.lm_head.out_features,), len(tokens))
    seen.scatter_reduce_(0, tokens, positions, reduce="amin")

    def project(hidden, targets, steps):
        logits = model.lm_head(hidden).float() - presence_penalty * (seen < steps[:, None])
        return -F.cross_entropy(logits / temperature, targets, reduction="none")

    parts = []
    for offset in range(0, len(tokens), 128):
        end = min(offset + 128, len(tokens))
        block = (states[start+offset-1:start+end-1], tokens[offset:end], positions[offset:end])
        parts.append(checkpoint(project, *block, use_reentrant=False, preserve_rng_state=False)
                     if torch.is_grad_enabled() else project(*block))
    return torch.cat(parts)


def terms(current, old, reference, advantage):
    ratio = (current - old).exp()
    policy = -torch.minimum(advantage * ratio, advantage * ratio.clamp(1 - CLIP, 1 + CLIP))
    d = reference - current
    return policy, d.expm1() - d, (ratio - 1).abs() > CLIP


class MergedProjection(torch.nn.Module):
    """Use the rollout's rounded weight while differentiating its FP32 LoRA factors."""

    def __init__(self, projection, scale):
        super().__init__()
        self.base = projection.base
        self.lora_A = projection.lora_A
        self.lora_B = projection.lora_B
        self.scale = scale

    @property
    def weight(self):
        return self.base.weight.float().addmm(self.lora_B, self.lora_A, alpha=self.scale).to(self.base.weight.dtype)

    def forward(self, inputs):
        return F.linear(inputs, self.weight, self.base.bias)


def merge_for_replay(model, scale):
    for name, layer in list(model.named_modules()):
        if hasattr(layer, "lora_A"):
            model.set_submodule(name, MergedProjection(layer, scale))


def adapter_parameters(model, scope):
    from posttraining.sft.benchmark import PROJECTION_COUNTS

    model.requires_grad_(False)
    params = [p.requires_grad_(True) for k, p in model.named_parameters() if k.endswith((".lora_A", ".lora_B"))]
    require(len(params) == 2 * PROJECTION_COUNTS[scope] and all(p.dtype == torch.float32 for p in params),
            "Unexpected active LoRA parameters")
    return params


def active_samples(groups):
    return [(s, a) for group in groups for s, a in zip(group, advantages([s["reward"] for s in group]), strict=True) if a]


def cache_reference(model, active, device):
    with torch.no_grad():
        for s, _ in active:
            cache = [action_logps(model, torch.tensor([prompt + tokens], device=device), len(prompt)).cpu()
                     for prompt, tokens, _ in decisions(s["requests"], s["lease"], s["task"])]
            torch.save(cache, Path(s["requests"]).with_name("reference-logps.pt"))


def update(model, params, optimizer, active, device):
    n = sum(s["tokens"] for s, _ in active)
    require(n > 0, "Cannot update an empty batch")
    set_recompute(model, True)
    model.train()
    optimizer.zero_grad(set_to_none=True)
    log_ratios, clipped, policy_sum, kl_sum = [], 0, 0.0, 0.0
    for s, a in active:
        cache = torch.load(Path(s["requests"]).with_name("reference-logps.pt"), weights_only=True)
        for (prompt, tokens, old), reference in zip(decisions(s["requests"], s["lease"], s["task"]), cache, strict=True):
            current = action_logps(model, torch.tensor([prompt + tokens], device=device), len(prompt))
            behavior = torch.tensor(old, device=device)
            policy, kl, clip = terms(current, behavior, reference.to(device), a)
            loss = (policy.sum() + BETA * kl.sum()) / n
            require(torch.isfinite(loss).item(), "Non-finite GRPO loss")
            loss.backward()
            policy_sum += policy.detach().sum().item()
            kl_sum += kl.detach().sum().item()
            clipped += int(clip.sum())
            log_ratios.append((current.detach() - behavior).abs().cpu())

    ratios = torch.cat(log_ratios)
    require(ratios.numel() == n, "Active token denominator differs from replay")
    grad = torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True).item()
    before = [p.detach().clone() for p in params]
    optimizer.step()
    changes = [torch.linalg.vector_norm(p.detach() - b).item() for p,b in zip(params, before, strict=True)]
    delta = math.hypot(*changes)
    require(math.isfinite(delta), "Non-finite adapter update")
    return dict(effective_update=delta > 0, grad_norm=grad, adapter_delta_l2=delta,
                changed_tensors=sum(x > 0 for x in changes), loss_clip=policy_sum/n, mean_kl=kl_sum/n,
                loss_total=(policy_sum + BETA*kl_sum)/n, replayed_tokens=n, clipped_tokens=clipped,
                clip_frac=clipped/n, max_abs_log_ratio=ratios.max().item(),
                p95_abs_log_ratio=ratios.quantile(.95).item(), p50_abs_log_ratio=ratios.median().item())
