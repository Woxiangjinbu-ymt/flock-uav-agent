"""Pinned native student decoding backends and execution budgets."""

MAX_CONTEXT = 32768
FALLBACK_CONTEXT = 49152
EVALUATION_CONTEXTS = (MAX_CONTEXT, FALLBACK_CONTEXT, 65536)
MAX_GENERATION = 2048
EVALUATION_GENERATIONS = (MAX_GENERATION, 4096)
HISTORICAL_EPISODE_TOKEN_LIMIT = 100000
SAMPLING = {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "repetition_penalty": 1.0}


def system_fingerprint(weight_revision, presence_penalty):
    return f"{weight_revision}:presence_penalty={float(presence_penalty) or 0.0}"


def validate_generation_budget(context_tokens, generation_tokens):
    if generation_tokens == 4096 and context_tokens != 65536:
        raise ValueError("4096 generation tokens require 65536 context tokens")


def output_budget(prompt_tokens, spent_tokens, episode_limit=None, context_tokens=MAX_CONTEXT,
                  generation_tokens=MAX_GENERATION):
    validate_generation_budget(context_tokens, generation_tokens)
    available = generation_tokens
    if episode_limit is not None:
        available = min(available, episode_limit - spent_tokens - prompt_tokens)
    if available < 1:
        return 0, "token_budget"
    if prompt_tokens + available > context_tokens:
        return 0, "context_length"
    return available, None
