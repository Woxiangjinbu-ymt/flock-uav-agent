from contextlib import nullcontext
from types import SimpleNamespace
import base64
import json

import pytest
import torch
from transformers import Qwen3_5ForCausalLM, Qwen3_5TextConfig

from posttraining.inference.cuda import TransformersModel
from posttraining.rl.demo import SAMPLER, initial_state, thinking_tokens, verify_prefixes
from posttraining.rl.objective import action_logps, adapter_parameters, terms
from posttraining.rl.r0_merge_audit import cache_lora_bf16
from posttraining.rl.pool import plan_for, train_scenes
from posttraining.sft.benchmark import attach_lora
from posttraining.sft.v2.data import roles
from runtime import executor as rt
import zipfile


def tiny(layers):
    cfg = Qwen3_5TextConfig(vocab_size=8, hidden_size=16, intermediate_size=24, head_dim=8,
                            num_hidden_layers=len(layers), num_attention_heads=2,num_key_value_heads=1,
                            linear_key_head_dim=8,linear_value_head_dim=8,linear_num_key_heads=1,
                            linear_num_value_heads=1, layer_types=layers, pad_token_id=0)
    return Qwen3_5ForCausalLM(cfg).eval()


@pytest.mark.parametrize("mlp,expected", [(False,228),(True,372)])
def test_adapter_coverage(mlp, expected):
    model = tiny((["linear_attention"]*3 + ["full_attention"])*6)
    attach_lora(model, 2, 4, include_mlp=mlp)
    assert len(adapter_parameters(model, "attn_mlp" if mlp else "attn")) == expected


def test_streamed_penalized_logps_match_replay():
    model = tiny(["full_attention"])
    wrapper = TransformersModel.__new__(TransformersModel)
    class Cpu:
        cuda = SimpleNamespace(reset_peak_memory_stats=lambda:None,max_memory_reserved=lambda:0,max_memory_allocated=lambda:0)
        def __getattr__(self, key):
            return getattr(torch,key)
        def tensor(self, data, **kwargs):
            return torch.tensor(data, **{**kwargs, "device":"cpu"})
    wrapper.torch, wrapper.model = Cpu(), model
    wrapper.presence_penalty, wrapper.generation_context = 1.5, nullcontext
    data = wrapper.generate([3,4,3],16,123,[],sampling=SAMPLER,record_logprobs=True)
    tokens = data["generated_ids"]
    assert len(tokens)==16 and len(set(tokens)) < len(tokens)
    ids = torch.tensor([[3,4,3]+tokens])
    replay = action_logps(model, ids, 3)
    assert (replay-torch.tensor(data["sample_logprobs"])).abs().max().item() < 1e-4


def test_cached_lora_preserves_unmerged_logits():
    model = tiny(["linear_attention", "full_attention"]).bfloat16()
    attach_lora(model, 2, 4, include_mlp=True)
    ids = torch.tensor([[3, 5, 2, 3]])
    with torch.no_grad():
        for name, p in model.named_parameters():
            if name.endswith(".lora_B"):
                p.normal_(std=.01)
        reference = model(ids).logits
        count = cache_lora_bf16(model)
        assert torch.equal(reference, model(ids).logits)
    factors = [p for name,p in model.named_parameters() if name.endswith((".lora_A", ".lora_B"))]
    assert 2*count == len(factors) > 0
    assert all(p.dtype == torch.bfloat16 and not p.requires_grad for p in factors)


def test_truncated_thinking_count_uses_generated_tokens():
    assert thinking_tokens({"reasoning_tokens": None, "generated_ids": [10] * 4096}) == 4096
    assert thinking_tokens({"reasoning_tokens": None, "generated_ids": [10, 248069, 11]}) == 1
    assert thinking_tokens({"reasoning_tokens": 0, "generated_ids": [10]}) == 0


def test_pre_render_deadline_checks_original_http_body(tmp_path, monkeypatch):
    wire = tmp_path/"agent-traces/modelio"
    wire.mkdir(parents=True)
    raw = b'{"messages":[1,2],"tools":[]}'
    encoded = dict(base64=base64.b64encode(raw).decode(), length=len(raw), sha256=rt.digest(raw))
    (wire/"trace.jsonl").write_text(json.dumps(dict(kind="http_request", data={"body":encoded})) + "\n")
    monkeypatch.setattr("posttraining.rl.demo.render", lambda tok, messages, tools, thinking: ({"input_ids":messages}, None))
    expected = rt.digest(b"[1,2]")
    event = dict(status=422, stop_reason="task_deadline", request_id="late", body_sha256=rt.digest(raw),
                 expected_input_ids_sha256=expected)
    assert verify_prefixes([event], tmp_path, None) == (True, {"late":expected})
    for change in ({"expected_input_ids_sha256":"wrong"}, {"body_sha256":"absent"}, {"generated_ids":[1]},
                   {"input_ids_sha256":"wrong"}, {"stop_reason":"input_prefix_mismatch"}):
        assert not verify_prefixes([{**event, **change}], tmp_path, None)[0]


def test_tis_caps_negative_advantage_and_preserves_raw_diagnostics():
    old = torch.tensor([-2., -2., -2., -1000.])
    current = (old + torch.tensor([1., 1.5, 5., 1.]).log()).requires_grad_()
    with torch.no_grad():
        current[-1] = -1.
    policy, _, clipped, capped = terms(current, old, current.detach(), -1.)
    torch.testing.assert_close(policy, torch.tensor([1., 1.5, 2., 2.]))
    assert clipped.tolist() == [False, True, True, True]
    assert capped.tolist() == [False, False, True, True]
    policy.sum().backward()
    torch.testing.assert_close(current.grad, torch.tensor([1., 1.5, 0., 0.]))


def test_batch_token_normalization_and_reference_kl():
    logps=torch.zeros(5, requires_grad=True)
    old=torch.zeros(5)
    advantage=torch.tensor([1.,1.,-1.,-1.,-1.])
    policy,kl,clipped,capped=terms(logps,old,old,advantage)
    assert torch.equal(kl,old) and not clipped.any() and not capped.any()
    (policy.sum()/5).backward()
    torch.testing.assert_close(logps.grad,-advantage/5)
    _,kl,_,_=terms(logps,old,torch.tensor([-.3,.1,-.2,0.,.6]),advantage)
    assert (kl>=0).all() and (kl>0).sum()==4


def test_only_train_zip_members_and_nonfirst_snapshot(tmp_path):
    split=roles()
    allowed={r["source_file"] for r in split if r["role"]=="train"}
    visited=[]
    with zipfile.ZipFile(rt.ZIP) as archive:
        class Guard:
            def read(self, name):
                assert name in allowed
                visited.append(name)
                return archive.read(name)
        scenes={s["id"]:s for _,s in train_scenes(Guard(),split)}
    assert len(visited)==len(set(visited))==51
    sid="0567e470"
    original=scenes[sid]
    k=next(i for i,t in enumerate(original["tasks"]) if t["id"]=="d7626c44")
    assert k>0
    for i in range(2):
        root=tmp_path/str(i)
        plan=plan_for(root,scenes,[dict(scene=sid,task="d7626c44",k=k)])
        scene=rt.read_json(root/"scenes"/plan["sessions"][0]["file"])
        assert scene["tasks"]==[original["tasks"][k]]
        assert {**scene,"tasks":original["tasks"]}==original
        assert initial_state(scene)==initial_state(original) and plan["protocol"]["freeze_initial_snapshot"]
