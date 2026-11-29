"""Regressions for decision weighting, recoverable updates and registered selection."""

import copy
import json
import zipfile

import pytest
import torch
import torch.nn.functional as F
from transformers import Qwen3_5ForCausalLM, Qwen3_5TextConfig

from posttraining.sft import benchmark
from posttraining.sft.v2 import acceptance, trainer
from runtime import student_validation_v2 as validation


def student():
    torch.manual_seed(123)
    config = Qwen3_5TextConfig(
        vocab_size=64,
        hidden_size=32,
        intermediate_size=64,
        head_dim=8,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        linear_key_head_dim=8,
        linear_value_head_dim=8,
        linear_num_key_heads=2,
        linear_num_value_heads=2,
        layer_types=["linear_attention", "full_attention"],
        max_position_embeddings=2048,
    )
    model = Qwen3_5ForCausalLM(config).requires_grad_(False)
    benchmark.attach_lora(model, 16, 32)
    return model


class SmallPack:
    def __init__(self):
        self.sequences = [(9, [(i * 2 + 1, 2, 4), (i * 2 + 2, 6, 9)]) for i in range(23)]
        self.tags = [["other"], ["late", "short"]] * 23

    def ids(self, i, device):
        return ((torch.arange(9, device=device) + i) % 64)[None]


def test_objective_matches_independent_rows_and_adapter_gradients():
    model = student()
    other = copy.deepcopy(model)
    ids = torch.arange(540)[None] % 64
    spans = [(1, 3, 5), (2, 15, 540)]
    fused = trainer.decision_losses(model, ids, spans)
    references = []
    for _, a, b in spans:
        hidden = other.model(input_ids=ids[:, :b], use_cache=False).last_hidden_state
        references.append(F.cross_entropy(other.lm_head(hidden[0, a - 1 : b - 1]).float(), ids[0, a:b]))
    separate = torch.stack(references)
    torch.testing.assert_close(fused, separate, atol=1e-5, rtol=1e-5)
    fused.mean().backward()
    separate.mean().backward()
    for (name, p), (_, q) in zip(model.named_parameters(), other.named_parameters(), strict=True):
        if p.requires_grad:
            torch.testing.assert_close(p.grad, q.grad, atol=2e-6, rtol=1e-4, msg=name)


def test_resume_replays_uncheckpointed_update(tmp_path, monkeypatch):
    pack = SmallPack()
    identity = {"checkpoint_off_max_tokens": 8}
    original = student()
    expected = copy.deepcopy(original)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    trainer.fit(expected, pack, a, identity, False, device="cpu")
    save = trainer.save_json

    def fail(path, value):
        if path.name == "progress.json" and value.get("update") == 4:
            raise RuntimeError("simulated interruption")
        save(path, value)

    with monkeypatch.context() as m:
        m.setattr(trainer, "save_json", fail)
        with pytest.raises(RuntimeError, match="simulated"):
            trainer.fit(copy.deepcopy(original), pack, b, identity, False, device="cpu")
    actual = copy.deepcopy(original)
    result = trainer.fit(actual, pack, b, identity, True, device="cpu")
    assert result["updates"] == 6
    for p, q in zip(actual.parameters(), expected.parameters(), strict=True):
        assert torch.equal(p, q)
    rows = list(map(json.loads, (b / "steps.jsonl").read_text().splitlines()))
    assert [r["sequence_count"] for r in rows] == [8, 8, 7] * 2
    assert rows[0]["learning_rate"] == 1e-4 and rows[-1]["learning_rate"] == 1e-5
    assert sum(r["decision_count"] for r in rows) == 92
    assert (b / "epoch-0.5/adapter.safetensors").stat().st_mode & 0o222 == 0
    for name in ("epoch-0.5", "epoch-1", "epoch-2"):
        assert (a / name / "adapter.safetensors").read_bytes() == (
            b / name / "adapter.safetensors"
        ).read_bytes()
    assert result["epochs"][0]["category_losses"]["short"]["supervised_tokens"] == 23 * 3


def test_early_stop_edges_and_fused_weights():
    assert trainer.halt_reason([1.0] * 200 + [45.0], [1.0] * 201)
    assert trainer.halt_reason([1.0] * 20, [10.01] * 20)
    assert trainer.halt_reason([float("nan")], [1.0])
    assert trainer.halt_reason([1.0] * 20, [10.0] * 20) is None
    model = student().eval()
    with torch.no_grad():
        for n, p in model.named_parameters():
            if n.endswith(".lora_B"):
                p.normal_(std=0.002)
        ids = torch.arange(16)[None]
        before = model(ids).logits
        count = acceptance.merge_lora(model, 2.0)
        after = model(ids).logits
    assert count == 9
    torch.testing.assert_close(before, after, atol=1e-5, rtol=1e-4)


def test_validation_opens_only_nine_members(tmp_path, monkeypatch):
    allowed = {r["source_file"] for r in validation.roles() if r["role"] == "internal_validation"}
    original = zipfile.ZipFile.read
    reads = set()

    def guarded(archive, name, *args, **kwargs):
        assert name in allowed
        reads.add(name)
        return original(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", guarded)
    validation.prepare(tmp_path)
    plan = validation.verified_plan(tmp_path)
    assert reads == allowed and plan["expected_tasks"] == 180 and plan["expected_checks"] == 1170
    first = tmp_path / "validation/scenes" / plan["sessions"][0]["file"]
    first.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Frozen scene"):
        validation.verified_plan(tmp_path)


def wave(passes):
    rows = [
        {"task": f"{sid}/{i}", "scene": sid, "pass": i < n}
        for sid, n in zip(validation.WAVES[0], passes)
        for i in range(20)
    ]
    return {"passed": sum(passes), "rows": rows}


def test_selection_and_paired_counts():
    assert validation.screen(wave([9, 0, 0]), wave([0, 0, 0])) == ["epoch-1", "epoch-2"]
    assert validation.screen(wave([5, 3, 0]), wave([0, 0, 0])) == ["epoch-1", "epoch-2"]
    assert validation.screen(wave([5, 4, 0]), wave([0, 0, 0])) == ["epoch-1"]
    assert validation.screen(wave([0, 0, 0]), wave([5, 4, 0])) == ["epoch-2"]
    a = [
        {"scene": s, "task": f"{s}/{i}", "pass": i == 1}
        for w in validation.WAVES
        for s in w
        for i in range(20)
    ]
    b = [{**r, "pass": r["task"].endswith("/2") or r["task"].endswith("/3")} for r in a]
    rows, score = validation.paired(a, b)
    assert len(rows) == 180 and score["overall"] == {
        "n": 180,
        "base": 9,
        "selected": 18,
        "gained": 18,
        "lost": 9,
    }
    assert score["paired_scene_bootstrap_95"] == pytest.approx([0.05, 0.05])


def test_policy_uses_dense_case_and_long_oom():
    data = [(n, []) for n in (8500, 16000, 24000, 32883, 47372, 29371)]
    cases = dict(zip(("8000", "16000", "24000", "33000", "47372", "dense"), range(6)))
    rec = {"status": "ok", "losses": [[1.0]], "peak_gib": 60, "median_seconds": 1.0}
    m = {name: {mode: dict(rec) for mode in ("off", "on")} for name in cases}
    assert acceptance.choose_policy(cases, m, 85, data) == (47372, 6.0)
    m["47372"]["off"] = {"status": "oom"}
    assert acceptance.choose_policy(cases, m, 85, data) == (33000, 6.0)
    m["dense"]["off"]["peak_gib"] = 87
    assert acceptance.choose_policy(cases, m, 85, data) == (0, 6.0)
    m["dense"]["on"]["peak_gib"] = 86
    with pytest.raises(ValueError, match="headroom"):
        acceptance.choose_policy(cases, m, 85, data)


def test_native_recurrence_is_scoped_to_inference(monkeypatch):
    import sys
    from contextvars import Context
    from types import SimpleNamespace

    from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen
    from posttraining.sft.v2 import kernels

    calls = []

    def torch_function(query, key, value, **kwargs):
        calls.append(("native", query.dtype, kwargs["use_qk_l2norm_in_kernel"]))
        return value, kwargs["initial_state"]

    def binding(query, key, value, **kwargs):
        calls.append(("optimized", query.dtype, kwargs["use_qk_l2norm_in_kernel"]))
        return value, kwargs["initial_state"]

    def recurrent(*args, **kwargs):
        return (binding if args else torch_function)(*args, **kwargs)

    monkeypatch.setitem(sys.modules, "posttraining.sft.v2.gated_delta", SimpleNamespace(prefill=None))
    monkeypatch.setattr(qwen, "torch_recurrent_gated_delta_rule", recurrent)
    monkeypatch.setattr(qwen, "torch_chunk_gated_delta_rule", lambda *args: None)
    kernels.install_gated_delta(qwen)
    others = [n for n in acceptance.FUNCTIONS if n != "torch_recurrent_gated_delta_rule"]
    installed = [getattr(qwen, n) for n in others]
    x = torch.ones(1, 1, 1, 4, dtype=torch.bfloat16)

    def update():
        return qwen.torch_recurrent_gated_delta_rule(x, x, x, x, x, initial_state=x,
                                                      output_final_state=True, use_qk_l2norm_in_kernel=True)

    with pytest.raises(RuntimeError, match="interrupted"):
        with kernels.native_recurrent_decode():
            update()
            Context().run(update)
            assert installed == [getattr(qwen, n) for n in others]
            raise RuntimeError("interrupted")
    update()
    assert calls == [("native", torch.bfloat16, True), ("optimized", torch.float32, False),
                     ("optimized", torch.float32, False)]
