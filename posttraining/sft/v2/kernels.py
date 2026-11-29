"""CUDA convolution bindings used by the v2 training and inference entry points."""

import inspect
from contextlib import contextmanager
from contextvars import ContextVar

import torch.nn.functional as F


# Training and other concurrent requests retain the default optimized binding.
_recurrent_override = ContextVar("flockcue_recurrent_override", default=None)


@contextmanager
def native_recurrent_decode():
    from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

    binding = qwen.torch_recurrent_gated_delta_rule._flockcue_binding
    native = inspect.getclosurevars(binding).nonlocals["torch_function"]
    token = _recurrent_override.set(native)
    try:
        yield native
    finally:
        _recurrent_override.reset(token)


def _activate(output, activation):
    if activation is None:
        return output
    if isinstance(output, tuple):
        values, *state = output
        return (F.silu(values), *state)
    return F.silu(output)


def install_convolutions(qwen):
    """Round the convolution to the activation dtype before applying SiLU."""
    prefill = qwen.causal_conv1d_fn
    update = qwen.causal_conv1d_update
    if hasattr(prefill, "_flockcue_binding") and hasattr(update, "_flockcue_binding"):
        return
    if hasattr(prefill, "_flockcue_binding") or hasattr(update, "_flockcue_binding"):
        raise RuntimeError("Partial v2 convolution installation")

    def split_prefill(hidden_states, weight, bias=None, activation=None, **kwargs):
        if activation not in (None, "silu", "swish"):
            return prefill(hidden_states, weight, bias, activation=activation, **kwargs)
        return _activate(prefill(hidden_states, weight, bias, activation=None, **kwargs), activation)

    def split_update(hidden_states, conv_state, weight, bias=None, activation=None, **kwargs):
        if activation not in (None, "silu", "swish"):
            return update(hidden_states, conv_state, weight, bias, activation=activation, **kwargs)
        raw = update(hidden_states, conv_state, weight, bias, activation=None, **kwargs)
        return _activate(raw, activation)

    split_prefill._flockcue_binding = prefill
    split_update._flockcue_binding = update
    qwen.causal_conv1d_fn = split_prefill
    qwen.causal_conv1d_update = split_update


def install_gated_delta(qwen):
    """Register optimized v2 bindings and dispatch the inference-only recurrent override."""
    from .gated_delta import prefill

    chunk = qwen.torch_chunk_gated_delta_rule
    recurrent = qwen.torch_recurrent_gated_delta_rule
    if hasattr(chunk, "_flockcue_binding") and hasattr(recurrent, "_flockcue_binding"):
        return
    if hasattr(chunk, "_flockcue_binding") or hasattr(recurrent, "_flockcue_binding"):
        raise RuntimeError("Partial v2 gated-delta installation")

    def chunked(
        query,
        key,
        value,
        g,
        beta,
        initial_state=None,
        output_final_state=False,
        use_qk_l2norm_in_kernel=False,
        **kwargs,
    ):
        options = {
            "initial_state": initial_state,
            "output_final_state": output_final_state,
            "use_qk_l2norm_in_kernel": use_qk_l2norm_in_kernel,
        }
        # The registered harness uses one dense sequence per request. Preserve the
        # installed optimized implementation for other callers' packed layouts.
        if (
            key.size(-1) != 128
            or value.size(-1) != 128
            or kwargs.get("chunk_size", 64) != 64
            or kwargs.get("cu_seqlens") is not None
            or any(kwargs.get(k) is not None for k in ("scale", "cu_seqlens_cpu", "chunk_indices"))
            or kwargs.get("head_first")
            or kwargs.get("state_v_first")
        ):
            return chunk(query, key, value, g=g, beta=beta, **options, **kwargs)
        return prefill(query, key, value, g, beta, **options)

    def decode(
        query,
        key,
        value,
        g,
        beta,
        initial_state=None,
        output_final_state=False,
        use_qk_l2norm_in_kernel=False,
        **kwargs,
    ):
        native = _recurrent_override.get()
        if native is not None:
            # The pinned native ABI takes the dense cache and its normalization flag.
            return native(query, key, value, g=g, beta=beta, initial_state=initial_state,
                          output_final_state=output_final_state, use_qk_l2norm_in_kernel=use_qk_l2norm_in_kernel)
        q, k = query.float(), key.float()
        if use_qk_l2norm_in_kernel:
            q, k = qwen.l2norm(q), qwen.l2norm(k)
        output, state = recurrent(
            q,
            k,
            value.float(),
            g=g.float(),
            beta=beta.float(),
            initial_state=initial_state,
            output_final_state=output_final_state,
            use_qk_l2norm_in_kernel=False,
            **kwargs,
        )
        return output.to(query.dtype), state

    chunked._flockcue_binding = chunk
    decode._flockcue_binding = recurrent
    qwen.torch_chunk_gated_delta_rule = chunked
    qwen.torch_recurrent_gated_delta_rule = decode
