"""Transformers BF16 text inference for Qwen3.5-2B on a single CUDA device."""
from contextlib import nullcontext
import json
import math
import time
from . import SAMPLING
from .timing import TokenTimes, generation_stats
from .weights import MANIFEST, verify_weights


def _cuda():
    import torch
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("student generation requires a BF16 CUDA device")
    return torch


class PresencePenaltyLogitsProcessor:
    """Subtract once per distinct token generated after this request's prompt."""
    def __init__(self, prompt_length, penalty):
        self.prompt_length = prompt_length
        self.penalty = penalty

    def __call__(self, input_ids, scores):
        generated = input_ids[:, self.prompt_length:]
        if generated.shape[1] == 0:
            return scores
        # Every occurrence gathers the original score, so duplicate writes agree.
        return scores.scatter(1, generated, scores.gather(1, generated) - self.penalty)


class SampleLogprobs(TokenTimes):
    """Stream the selected scalar and release the current vocabulary vector on put()."""

    def __init__(self, temperature):
        super().__init__()
        self.temperature = temperature
        self.values = []

    def __call__(self, input_ids, scores):
        self.logps = (scores[0] / self.temperature).log_softmax(-1)
        return scores

    def put(self, value):
        if self.prompt_seen:
            self.values.append(self.logps[value.item()].item())
            del self.logps
        super().put(value)


class TransformersModel:
    def __init__(self, path, adapter_dir=None, *, attention=None, presence_penalty=0.0):
        from transformers import Qwen3_5ForCausalLM
        if not math.isfinite(presence_penalty):
            raise ValueError("presence_penalty must be finite")
        self.presence_penalty = presence_penalty
        self.torch = _cuda()
        self.generation_context = nullcontext
        verify_weights(path)
        loaded, report = Qwen3_5ForCausalLM.from_pretrained(str(path), local_files_only=True, dtype=self.torch.bfloat16,
                                                trust_remote_code=False, use_safetensors=True,
                                                output_loading_info=True,
                                                **({"attn_implementation": attention} if attention else {}))
        for field in ("missing_keys", "mismatched_keys", "error_msgs", "unexpected_keys"):
            problems = report[field]
            # The pinned 2B checkpoint also ships the vision tower and MTP.
            if field == "unexpected_keys":
                problems = [k for k in problems if not k.startswith(("mtp.", "model.visual."))]
            if problems:
                raise ValueError(f"Unusable student checkpoint: {field}: {sorted(map(str, problems))[:4]}")
        self.load_info = {"class": type(loaded).__name__, "config_model_type": loaded.config.model_type,
                          "missing_keys": 0, "mismatched_keys": 0, "error_msgs": 0,
                          "unused_checkpoint_keys": len(report["unexpected_keys"])}
        self.model = loaded.to("cuda")
        if adapter_dir is not None:
            from ..sft.checkpoint import load_adapter
            revision = json.loads(MANIFEST.read_bytes())["revision"]
            self.load_info["adapter"] = load_adapter(self.model, adapter_dir, revision)
        self.model.eval()

    def generate(self, ids, limit, seed, eos, *, cutoff=None, sampling=None, record_logprobs=False):
        started = time.monotonic()
        sampling = SAMPLING if sampling is None else sampling
        if record_logprobs and (sampling["top_p"] != 1.0 or sampling["top_k"] != 0):
            raise ValueError("Behavior recording requires full-vocabulary sampling")
        clock = SampleLogprobs(sampling["temperature"]) if record_logprobs else TokenTimes()
        self.torch.cuda.reset_peak_memory_stats()
        self.torch.manual_seed(seed)
        prompt = self.torch.tensor([ids], dtype=self.torch.long, device="cuda")
        time_limit = {} if cutoff is None else {"max_time": max(0.001, cutoff - time.time())}
        processors = ([PresencePenaltyLogitsProcessor(len(ids), self.presence_penalty)]
                      if self.presence_penalty else [])
        if record_logprobs:
            processors.append(clock)
        with self.torch.inference_mode(), self.generation_context():
            whole = self.model.generate(input_ids=prompt, attention_mask=self.torch.ones_like(prompt),
                                        logits_processor=processors or None, streamer=clock, do_sample=True, max_new_tokens=limit, eos_token_id=eos,
                                        pad_token_id=self.model.generation_config.pad_token_id, **sampling, **time_limit)
        output = whole[0, len(ids):].tolist()
        if clock.count != len(output):
            raise ValueError("streamed token count differs from generated IDs")
        result = generation_stats(output, started, time.monotonic(), source="transformers_token_stream",
                                first=clock.first, last=clock.last,
                                reserved=self.torch.cuda.max_memory_reserved(),
                                allocated=self.torch.cuda.max_memory_allocated())
        if record_logprobs:
            result["sample_logprobs"] = clock.values
        return result
