"""R0.1: compare inference-only representations of the sealed epoch-3 adapter."""

import argparse
from functools import wraps
from pathlib import Path
import signal
from unittest.mock import patch

import torch

from posttraining.inference import SAMPLING
from posttraining.inference.cuda import PresencePenaltyLogitsProcessor
from posttraining.inference.timing import TokenTimes
from posttraining.inference.weights import verify_weights
from posttraining.sft.adapter import REVISION
from posttraining.sft.benchmark import load_text_model
from posttraining.sft.checkpoint import load_adapter
from posttraining.sft.v2.acceptance import idle_gpu, machine, merge_lora
from posttraining.sft.v2.data import head, require, verify_source
from posttraining.sft.v2.kernels import native_recurrent_decode
from posttraining.sft.v3.data import TrainingPack
from runtime.executor import save_json

WEIGHTS = '504ccc4019001576f66186f149bae7d2421314bec0e000ca01e077595f1e5502'


def cache_lora_bf16(model):
    projections = [layer for layer in model.modules() if hasattr(layer, "lora_A")]
    for layer in projections:
        layer.lora_A = torch.nn.Parameter(layer.lora_A.bfloat16(), requires_grad=False)
        layer.lora_B = torch.nn.Parameter(layer.lora_B.bfloat16(), requires_grad=False)
    return len(projections)


def prefixes(pack):
    spans = [(i, row, start) for i, (_, group) in enumerate(pack.sequences) for row, start, _ in group]
    selected = {}
    for target in (8000, 20000, 31000):
        i, row, start = min(spans, key=lambda span: abs(span[2] - target))
        selected[target] = (dict(sequence=i, row=row, prompt_tokens=start), pack.ids(i, 'cuda')[:, :start])
    return selected


def observations(model, ids):
    logits = model(input_ids=ids, use_cache=False, logits_to_keep=1).logits[0, -1].float()
    seq = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), do_sample=False,
                         max_new_tokens=64, eos_token_id=None)
    tokens = seq[0, ids.shape[1]:].tolist()
    require(len(tokens) == 64 and torch.isfinite(logits).all(), 'Incomplete greedy observation')
    return logits, tokens


def compare(reference, candidate):
    a, tokens = reference
    b, other = candidate
    delta = a - b
    matches = [x == y for x, y in zip(tokens, other, strict=True)]
    top = lambda v: set(v.topk(5).indices.tolist())
    return dict(logits_max_abs=delta.abs().max().item(), logits_relative_l2=(delta.norm()/a.norm()).item(),
                top1_agree=bool(a.argmax() == b.argmax()), top5_overlap=len(top(a) & top(b)) / 5,
                greedy_matches_16=sum(matches[:16]), greedy_matches_64=sum(matches),
                first_divergence=next((i for i, match in enumerate(matches, 1) if not match), None),
                greedy_ids=other)


def merge_stats(model, scale):
    rows = []
    for name, layer in model.named_modules():
        if hasattr(layer, 'lora_A'):
            base = layer.base.weight.float()
            a, b = layer.lora_A, layer.lora_B
            update = (b @ a).mul_(scale).norm()
            merged = base.addmm(b, a, alpha=scale)
            rounded = merged.bfloat16().float()
            rows.append(dict(name=name, relative_update=(update/base.norm()).item(),
                             relative_roundoff=((rounded-merged).norm()/update).item()))
    count = merge_lora(model, scale)
    require(len(rows) == count == 186 and all(torch.isfinite(p).all() for p in model.parameters()),
            'Invalid merged weights')
    return rows


def timed(model, ids, count=256):
    torch.manual_seed(123)
    clock = TokenTimes()
    model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), do_sample=True, eos_token_id=None,
                   max_new_tokens=count, streamer=clock, logits_processor=[PresencePenaltyLogitsProcessor(ids.shape[1], 1.5)],
                   **SAMPLING)
    require(clock.count == count, 'Incomplete timing interval')
    return clock.last - clock.first


def measure(models, ids, orders):
    for model in models.values():
        timed(model, ids, 16)
    runs = []
    for block, order in enumerate(orders, 1):
        for arm in order:
            seconds = timed(models[arm], ids)
            runs.append(dict(block=block, arm=arm, decode_seconds=seconds, decode_tokens_per_second=255/seconds))
    return runs


def compile_probe(model, ids):
    # Prefill stays eager. Compare the first cached decode on the same token and state.
    eager = model.forward
    compiled = torch.compile(eager, fullgraph=True)

    @wraps(eager)
    def dispatch(*args, **kwargs):
        forward = compiled if kwargs['input_ids'].shape[1] == 1 else eager
        return forward(*args, **kwargs)

    def second_logits():
        result = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), do_sample=False,
                                max_new_tokens=2, eos_token_id=None, output_logits=True, return_dict_in_generate=True)
        return result.logits[1].float()

    def expired(*_):
        raise TimeoutError('compile probe exceeded 300 seconds')

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(300)
    try:
        baseline = second_logits()
        with patch.object(model, 'forward', dispatch):
            drift = (second_logits()-baseline).abs().max().item()
            if not drift <= 0.1:
                return dict(status='drift', logits_max_abs=drift)
        runs = []
        for block, order in enumerate(('CD', 'DC', 'DC', 'CD'), 1):
            for arm in order:
                with patch.object(model, 'forward', dispatch if arm == 'D' else eager):
                    seconds = timed(model, ids)
                runs.append(dict(block=block, arm=arm, decode_seconds=seconds, decode_tokens_per_second=255/seconds))
        return dict(status='complete', logits_max_abs=drift, runs=runs)
    except Exception as exc:  # This exploratory arm explicitly records compiler failures.
        return dict(status='error', error_type=type(exc).__name__, reason=str(exc)[:2400])
    finally:
        signal.alarm(0)


@torch.inference_mode()
def audit(args):
    verify_source()
    hw = machine()
    idle_gpu(hw)
    pack = TrainingPack(args.pack)
    samples = prefixes(pack)
    report = dict(commit=head(), machine=hw, base_manifest=verify_weights(args.model), weights=WEIGHTS,
                  pack=pack.release_sha256, recurrent='native_recurrent_decode', seed=123,
                  timing=dict(new_tokens=256, decode_intervals=255, presence_penalty=1.5, **SAMPLING))
    models = {}
    for arm in 'ABC':
        model = load_text_model(args.model).eval()
        cfg = load_adapter(model, args.adapter, REVISION)
        require((cfg['weights_sha256'], cfg['rank'], cfg['alpha']) == (WEIGHTS, 32, 64), 'Unexpected adapter')
        if arm == 'B':
            cache_lora_bf16(model)
        if arm == 'C':
            report['projections'] = merge_stats(model, cfg['alpha']/cfg['rank'])
        models[arm] = model
    report['samples'] = {}
    with native_recurrent_decode():
        for target, (info, ids) in samples.items():
            reference = observations(models['A'], ids)
            row = {**info, 'greedy_ids_A': reference[1]}
            for arm in 'BC':
                row[arm] = compare(reference, observations(models[arm], ids))
            report['samples'][str(target)] = row
        ids = samples[20000][1]
        report['runs'] = measure(models, ids, ('ABC', 'CBA', 'CBA', 'ABC'))
        gate = report['samples']['8000']['C']
        report['r02_allowed'] = gate['logits_max_abs'] <= 1.0 and gate['greedy_matches_16'] == 16
        report['cache_exact'] = all(r['B']['logits_max_abs'] == 0 and r['B']['greedy_matches_64'] == 64
                                    for r in report['samples'].values())
        save_json(args.output, report)
        report['compile'] = compile_probe(models['C'], ids)
    save_json(args.output, report)
    print('R0.1 complete', {k: report[k] for k in ('r02_allowed', 'cache_exact')}, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('model', 'adapter', 'pack', 'output'):
        parser.add_argument('--'+arg, type=Path, required=True)
    audit(parser.parse_args())
