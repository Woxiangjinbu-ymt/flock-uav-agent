"""Qwen3.5 chunked gated delta with ordered IEEE FP32 products on CUDA."""

import torch
import torch.nn.functional as F
import triton
import triton.language as tl
from fla.ops.common.chunk_delta_h import chunk_gated_delta_rule_bwd_dhu
from fla.ops.utils.constant import RCP_LN2
from transformers.models.qwen3_5.modeling_qwen3_5 import l2norm


@triton.jit(do_not_specialize=["blocks"])
def _gated_delta_state(
    W,
    U,
    KEYS,
    DECAY,
    INITIAL,
    STATES,
    FINAL,
    blocks,
    K: tl.constexpr,
    V: tl.constexpr,
    C: tl.constexpr,
    TILE: tl.constexpr,
):
    head = tl.program_id(0)
    key = tl.arange(0, K)
    time = tl.arange(0, C)
    value = tl.program_id(1) * TILE + tl.arange(0, TILE)
    state_offset = key[:, None] * V + value[None, :]
    state = tl.load(INITIAL + head * K * V + state_offset)
    gather_index = tl.arange(0, TILE)[None, :] * 0
    for block in range(blocks):
        index = head * blocks + block
        tl.store(STATES + index * K * V + state_offset, state)
        prediction = tl.full((C, TILE), 0, tl.float32)
        for j in range(K):
            weights = tl.load(W + index * C * K + time * K + j)
            row = tl.gather(state, gather_index + j, axis=0)
            prediction = tl.fma(weights[:, None], row, prediction)
        correction = tl.load(U + index * C * V + time[:, None] * V + value[None, :]) - prediction
        update = tl.full((K, TILE), 0, tl.float32)
        for j in range(C):
            keys = tl.load(KEYS + index * C * K + j * K + key)
            row = tl.gather(correction, gather_index + j, axis=0)
            update = tl.fma(keys[:, None], row, update)
        # Keep the state decay and residual addition as two rounded operations.
        state = state * tl.load(DECAY + index) + update
    tl.store(FINAL + head * K * V + state_offset, state)


def _tokens(blocks):
    return blocks.flatten(2, 3).transpose(1, 2).contiguous()


class GatedDeltaScan(torch.autograd.Function):
    @staticmethod
    def forward(
        ctx,
        query,
        key,
        values,
        weights,
        scores,
        decay,
        raw_query,
        raw_key,
        log_decay,
        initial,
    ):
        batch, heads, blocks, block_size, k = weights.shape
        v = values.size(-1)
        states = weights.new_empty(batch, heads, blocks, k, v)
        final = torch.empty_like(initial, memory_format=torch.contiguous_format)
        _gated_delta_state[(batch * heads, v // 8)](
            weights.contiguous(),
            values.contiguous(),
            key.contiguous(),
            decay.contiguous(),
            initial.contiguous(),
            states,
            final,
            blocks,
            k,
            v,
            block_size,
            8,
            num_warps=2,
            num_stages=1,
            enable_fp_fusion=False,
        )
        correction = values - weights @ states
        ctx.set_materialize_grads(False)
        ctx.save_for_backward(
            query,
            key,
            weights,
            scores,
            decay,
            raw_query,
            raw_key,
            log_decay,
            initial,
            states,
            correction,
        )
        return query @ states + scores @ correction, final

    @staticmethod
    def backward(ctx, dy, dfinal):
        (
            query,
            key,
            weights,
            scores,
            decay,
            raw_query,
            raw_key,
            log_decay,
            initial,
            states,
            correction,
        ) = ctx.saved_tensors
        if dy is None:
            dy = torch.zeros_like(correction)
        local = scores.mT @ dy
        # The FLA reverse scan returns the gradient of each block's outgoing state.
        adjoint, _, _ = chunk_gated_delta_rule_bwd_dhu(
            q=_tokens(raw_query),
            k=_tokens(raw_key),
            w=_tokens(weights),
            do=_tokens(dy),
            dv=_tokens(local),
            g=_tokens(log_decay) * RCP_LN2,
            h0=initial,
            dht=None if dfinal is None else dfinal.contiguous(),
            scale=1.0,
            chunk_size=weights.size(3),
        )
        outgoing = adjoint.transpose(1, 2).contiguous()
        dz = local + key @ outgoing
        dinitial = (
            query[:, :, 0].mT @ dy[:, :, 0]
            + decay[:, :, 0] * outgoing[:, :, 0]
            - weights[:, :, 0].mT @ dz[:, :, 0]
        )
        return (
            dy @ states.mT,
            correction @ outgoing.mT,
            dz,
            -(dz @ states.mT),
            dy @ correction.mT,
            (states * outgoing).sum(dim=(-1, -2), keepdim=True),
            None,
            None,
            None,
            dinitial,
        )


def prefill(
    query,
    key,
    value,
    g,
    beta,
    initial_state=None,
    output_final_state=False,
    use_qk_l2norm_in_kernel=False,
):
    batch, length, heads, width = key.shape
    block = 64
    pad = (-length) % block

    def head_major(tensor):
        return tensor.transpose(1, 2).to(torch.float32, memory_format=torch.contiguous_format)

    def chunks(tensor):
        padding = (0, 0, 0, pad) if tensor.ndim == 4 else (0, pad)
        return F.pad(tensor, padding).unflatten(2, (-1, block))

    q, k, v, log_gate, beta = map(head_major, (query, key, value, g, beta))
    if use_qk_l2norm_in_kernel:
        q, k = l2norm(q), l2norm(k)
    q, k, v, log_gate, beta = map(chunks, (q * width**-0.5, k, v, log_gate, beta))
    cumulative = log_gate.cumsum(-1)
    upper = torch.ones(block, block, dtype=torch.bool, device=g.device).triu(1)
    pairwise = (cumulative.unsqueeze(-1) - cumulative.unsqueeze(-2)).masked_fill(upper, -torch.inf).exp()
    weighted_keys = k * beta.unsqueeze(-1)
    system = (weighted_keys @ k.mT) * pairwise
    scores = (q @ k.mT) * pairwise
    prefix = cumulative.exp().unsqueeze(-1)
    values = torch.linalg.solve_triangular(system, v * beta.unsqueeze(-1), upper=False, unitriangular=True)
    weights = torch.linalg.solve_triangular(system, weighted_keys * prefix, upper=False, unitriangular=True)
    keys = k * (cumulative[..., -1:] - cumulative).exp().unsqueeze(-1)
    initial = (
        values.new_zeros(batch, heads, width, value.size(-1))
        if initial_state is None
        else initial_state.to(values)
    )
    result, final = GatedDeltaScan.apply(
        q * prefix,
        keys,
        values,
        weights,
        scores,
        cumulative[..., -1].exp()[..., None, None],
        q,
        k,
        cumulative,
        initial,
    )
    return _tokens(result)[:, :length].to(query.dtype).contiguous(), final if output_final_state else None
