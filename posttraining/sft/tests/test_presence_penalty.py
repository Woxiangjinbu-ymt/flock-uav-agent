"""Inference sampling, request provenance and registered generation budgets."""
from contextlib import nullcontext
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import torch

from posttraining.inference import output_budget, server
from posttraining.inference.cuda import PresencePenaltyLogitsProcessor, TransformersModel
from posttraining.sft import adapter
from runtime import student_validation as validation


@pytest.mark.parametrize("penalty", [0.8, 1.5])
def test_distinct_generated_ids_per_row(penalty):
    scores = torch.arange(12).reshape(2, 6).float() - 6
    # ID 1 or 4 is repeated in its row's prompt and generated suffix. ID 3 is prompt-only.
    prompt = torch.tensor([[1, 3, 1], [4, 3, 4]])
    suffix = torch.tensor([[1, 1, 5], [4, 4, 2]])
    processor = PresencePenaltyLogitsProcessor(prompt.shape[1], penalty)
    assert processor(prompt, scores) is scores
    expected = scores.clone()
    expected[0, [1, 5]] -= penalty
    expected[1, [4, 2]] -= penalty
    assert torch.equal(processor(torch.cat((prompt, suffix), 1), scores), expected)


def test_transformers_applies_presence_before_temperature():
    from transformers import GPT2Config, GPT2LMHeadModel

    torch.manual_seed(42)
    model = GPT2LMHeadModel(GPT2Config(vocab_size=12, n_layer=1, n_head=1, n_embd=8,
                                       eos_token_id=None, pad_token_id=0)).eval()
    ids = torch.tensor([[2, 4, 2]])
    result = model.generate(ids, attention_mask=torch.ones_like(ids), do_sample=True, temperature=0.5,
                            top_k=0, max_new_tokens=2, return_dict_in_generate=True, output_scores=True,
                            output_logits=True, logits_processor=[PresencePenaltyLogitsProcessor(3, 1.5)])
    assert torch.equal(result.scores[0], result.logits[0] / 0.5)
    expected = result.logits[1].clone()
    expected[0, result.sequences[0, 3]] -= 1.5
    assert torch.equal(result.scores[1], expected / 0.5)


@pytest.mark.parametrize("penalty", [0.0, 0.8])
def test_engine_registers_processor_for_each_new_prompt(penalty):
    engine = TransformersModel.__new__(TransformersModel)
    engine.torch = SimpleNamespace(inference_mode=torch.inference_mode, manual_seed=torch.manual_seed,
                                   tensor=lambda data, **kw: torch.tensor(data, dtype=kw["dtype"]),
                                   long=torch.long, ones_like=torch.ones_like, cuda=Mock())
    engine.generation_context = nullcontext
    engine.presence_penalty = penalty
    engine.model = Mock()
    engine.model.generation_config.pad_token_id = 0

    def generate(input_ids, streamer, logits_processor, **kwargs):
        if penalty:
            (processor,) = logits_processor
            assert processor.prompt_length == input_ids.shape[1]
            assert processor.penalty == penalty
        else:
            assert logits_processor is None
        token = torch.tensor([[1]])
        streamer.put(input_ids)
        streamer.put(token)
        return torch.cat((input_ids, token), dim=1)

    engine.model.generate.side_effect = generate
    for prompt in ([3, 2, 4], [3, 2, 4, 1, 1]):
        assert engine.generate(prompt, 1, 42, [5])["generated_ids"] == [1]


@pytest.mark.parametrize("penalty", [0.0, 1.5])
def test_provider_and_request_record_effective_penalty(tmp_path, monkeypatch, penalty):
    tok = adapter.load_tokenizer()
    factory = Mock(return_value=Mock(load_info={}))
    monkeypatch.setattr(server, "TransformersModel", factory)
    monkeypatch.setattr(adapter, "load_tokenizer", lambda path: tok)
    log = tmp_path / "requests.jsonl"
    student = server.Student(None, None, log, **({"presence_penalty": penalty} if penalty else {}))
    assert factory.call_args.kwargs["presence_penalty"] == penalty
    sampling = student.info["sampling"]
    assert sampling == {**server.SAMPLING, "presence_penalty": penalty}
    fingerprint = student.info["system_fingerprint"]
    assert fingerprint.endswith(f":presence_penalty={penalty}")
    body = {"model": student.name, "temperature": sampling["temperature"],
            "messages": [{"role": "user", "content": "Hello."}]}
    headers = {"X-Student-Task": "fixture", "X-Student-Lease": "lease",
               "X-Student-Request": "1", "X-Student-Cutoff": "9999999999"}
    student.engine.generate.return_value = {"generated_ids": tok.encode("</think>\n\nDone.") + [248046],
                                            "timing": {}, "peak_allocated_bytes": 0}
    assert student.complete({**body, "presence_penalty": penalty + 1}, headers, "invalid")[0] == 422
    status, reply = student.complete(body, headers, "original")
    assert status == 200 and reply["system_fingerprint"] == fingerprint
    assert student.complete(body, headers, "original") == (status, reply)
    logged = json.loads(log.read_text())
    assert logged["presence_penalty"] == penalty and logged["system_fingerprint"] == fingerprint
    assert logged["turn"] == 1
    api = Mock()
    api.call.return_value = student.info.copy()
    monkeypatch.setattr(validation.rt, "API", lambda *_: api)
    registered = {**student.info, "sft_weights_sha256": None}
    assert validation.check_provider("http://localhost/v1", "base", {"student": registered})["sampling"] == sampling
    api.call.return_value["system_fingerprint"] = "wrong"
    with pytest.raises(ValueError, match="does not match"):
        validation.check_provider("http://localhost/v1", "base", {"student": registered})


@pytest.mark.parametrize("context", [32768, 49152])
def test_4096_requires_65536_before_loading_model(context):
    with pytest.raises(ValueError, match="4096.*65536"):
        server.Student(None, None, None, context, 4096)
    with pytest.raises(ValueError, match="4096.*65536"):
        validation.build_plan(context_tokens=context, generation_tokens=4096)
    assert output_budget(47104, 0, context_tokens=65536, generation_tokens=4096) == (4096, None)
    assert output_budget(61441, 0, context_tokens=65536, generation_tokens=4096) == (0, "context_length")


@pytest.mark.parametrize("args,expected", [(["--generation-tokens", "4096", "--context-tokens", "49152"], "4096"),
                                           (["--presence-penalty", "nan"], "finite")])
def test_cli_rejects_invalid_configuration(args, expected, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server", "--model", ".", "--port", "0", "--log", "unused", *args])
    with pytest.raises(SystemExit) as exit_info:
        server.main()
    assert exit_info.value.code == 2 and expected in capsys.readouterr().err
