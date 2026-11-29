"""Route A persistence, gradient normalization, segment logging and accumulation."""

import copy
import json

import pytest
import torch
import torch.nn.functional as F
from torch import nn

from posttraining.sft import benchmark, checkpoint
from posttraining.sft.v2 import trainer as v2
from posttraining.sft.v3 import trainer as v3
from posttraining.sft.tests.test_v2 import SmallPack, student


def test_scope_round_trip(tmp_path):
    base = nn.Module()
    base.layer = nn.ModuleDict(
        {
            group: nn.ModuleDict({k: nn.Linear(4, 4) for k in names})
            for group, names in benchmark.PROJECTIONS_WITH_MLP.items()
        }
    )
    for mlp, scope in ((False, "attn"), (True, "attn_mlp")):
        trained = copy.deepcopy(base).requires_grad_(False)
        counts, _ = benchmark.attach_lora(trained, 32, 64, include_mlp=mlp)
        assert sum(name.startswith("mlp.") for name in counts) == (3 if mlp else 0)
        with torch.no_grad():
            for name, p in trained.named_parameters():
                if name.endswith("lora_B"):
                    p.uniform_()
        cfg = checkpoint.save_adapter(trained, tmp_path, 32, 64, "test")
        assert cfg["target_scope"] == scope
        if not mlp:
            cfg.pop("target_scope")
            (tmp_path / checkpoint.CONFIG).write_text(json.dumps(cfg))
        restored = copy.deepcopy(base)
        checkpoint.load_adapter(restored, tmp_path, "test")
        for n, p in checkpoint._parameters(restored).items():
            assert torch.equal(p, trained.get_parameter(n))
        if mlp:
            cfg["target_scope"] = "attn"
            (tmp_path / checkpoint.CONFIG).write_text(json.dumps(cfg))
            with pytest.raises(ValueError, match="projection names"):
                checkpoint.load_adapter(copy.deepcopy(base), tmp_path, "test")


@pytest.mark.parametrize("mode", v3.MODES)
def test_mixed_length_update_matches_independent_cross_entropy(mode):
    pack = SmallPack()
    pack.thought = [0, 2, 1, 0]
    group = [0, 1]
    model = student()
    other = copy.deepcopy(model)
    spans = [s for i in group for s in pack.sequences[i][1]]
    _, actual, logs = v3.backward_update(
        model, pack, group, {"checkpoint_off_max_tokens": 0, "loss_weighting": mode}, "cpu", spans
    )
    losses, weights = [], []
    for i in group:
        for r, a, b in pack.sequences[i][1]:
            ids = pack.ids(i, "cpu")[:, :b]
            output = other(input_ids=ids, use_cache=False)
            ce = F.cross_entropy(output.logits[0, a - 1 : b - 1], ids[0, a:b], reduction="none")
            w = torch.ones_like(ce)
            if mode == "action_weighted":
                w[: pack.thought[r - 1]] = 0.4
            if mode == "decision":
                w /= b - a
            losses.append((ce * w).sum())
            weights.append(w.sum())
            assert logs["segment_ce_sums"][r - 1] == pytest.approx(
                [ce[: pack.thought[r - 1]].sum().item(), ce[pack.thought[r - 1] :].sum().item()], abs=1e-5
            )
    expected = torch.stack(losses).sum() / torch.stack(weights).sum()
    expected.backward()
    assert expected.item() == pytest.approx(actual, abs=1e-5)
    for n, p in model.named_parameters():
        if p.requires_grad:
            torch.testing.assert_close(p.grad, other.get_parameter(n).grad, atol=3e-6, rtol=1e-4)


def test_route_a_epoch_outputs(tmp_path, monkeypatch):
    pack = SmallPack()
    pack.thought = [0, 2] * 23
    monkeypatch.setattr(v3, "probes", lambda model, device: {"rows": list(range(12))})
    ident = {**v3.RECIPE, "checkpoint_off_max_tokens": 0, "loss_weighting": "token"}
    # Use the real fit loop with small projections on CPU.
    model = student()
    ident.update(rank=16, alpha=32)
    v2.fit(
        model,
        pack,
        tmp_path,
        ident,
        False,
        "cpu",
        backward_update=v3.backward_update,
        epoch_summary=v3.record_epoch,
    )
    report = json.loads((tmp_path / "summary.json").read_text())
    for epoch in report["epochs"]:
        assert set(epoch["categories"]) == set(v3.CATEGORIES)
        assert set(epoch["length_bins"]) == set(v3.BINS)
        assert sum(b["tokens"] for b in epoch["segments"].values()) == 115
        assert len(epoch["v1_probes"]["rows"]) == 12
    assert [r["epoch"] for r in report["epochs"]] == [1, 2, 3]
    assert {p.name for p in tmp_path.glob("epoch-*")} == {"epoch-0.5", "epoch-1", "epoch-2", "epoch-3"}
    assert all(
        json.loads(s)["decision_count"] >= 12 for s in (tmp_path / "steps.jsonl").read_text().splitlines()
    )
