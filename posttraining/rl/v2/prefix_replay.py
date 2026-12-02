"""Replay consecutive decisions together when their complete token prefixes match."""

import torch
from torch.nn import functional as F
from torch.utils.checkpoint import checkpoint

from posttraining.rl.objective import TEMPERATURE


def merge_decisions(decisions):
    ids, spans = [], []
    for prompt, tokens, old in decisions:
        if spans and (len(prompt) < len(ids) or prompt[:len(ids)] != ids):
            yield ids, spans
            spans = []
        ids = prompt + tokens
        spans.append((len(prompt), len(ids), old))
    if spans:
        yield ids, spans


def action_logps_merged(model, ids, spans, *, temperature=TEMPERATURE, presence_penalty=1.5):
    hidden = model.model(input_ids=ids, use_cache=False, return_dict=True).last_hidden_state[0]

    def block(states, targets, steps, seen):
        logits = model.lm_head(states).float() - presence_penalty * (seen < steps[:, None])
        return -F.cross_entropy(logits / temperature, targets, reduction="none")

    parts = []
    for start, end, _ in spans:
        targets = ids[0, start:end]
        positions = torch.arange(len(targets), device=ids.device)
        first_seen = positions.new_full((model.lm_head.out_features,), len(targets))
        first_seen.scatter_reduce_(0, targets, positions, reduce="amin")

        for offset in range(0, len(targets), 128):
            stop = min(offset + 128, len(targets))
            args = hidden[start+offset-1:start+stop-1], targets[offset:stop], positions[offset:stop], first_seen
            parts.append(checkpoint(block, *args, use_reentrant=False, preserve_rng_state=False)
                         if torch.is_grad_enabled() else block(*args))
    return torch.cat(parts)
