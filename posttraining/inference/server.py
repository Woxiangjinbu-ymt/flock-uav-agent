"""Serve one frozen student on loopback for FlockCue's paired task evaluation."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import threading
import time
import traceback

from posttraining.inference import (EVALUATION_CONTEXTS, EVALUATION_GENERATIONS,
                                   MAX_CONTEXT, MAX_GENERATION, SAMPLING, output_budget, system_fingerprint, validate_generation_budget)
from posttraining.inference.cuda import TransformersModel
from posttraining.inference.weights import MANIFEST
from posttraining.sft import adapter
from posttraining.sft.history import InputRejected


def rejection(code):
    return 422, {"error": {"type": "student_stop", "code": code, "message": code}}


class Student:
    def __init__(self, model_path, adapter_dir, log, context_tokens=MAX_CONTEXT,
                 generation_tokens=MAX_GENERATION, *, v2=False, unmerged=False, presence_penalty=0.0):
        validate_generation_budget(context_tokens, generation_tokens)
        self.v2 = v2
        self.tokenizer = adapter.load_tokenizer(model_path)
        self.engine = TransformersModel(model_path, adapter_dir, attention="sdpa" if v2 else None,
                                        presence_penalty=presence_penalty)
        self.name = "qwen35-2b-sft" if adapter_dir else "qwen35-2b-base"
        base_revision = json.loads(MANIFEST.read_bytes())["revision"]
        self.fingerprint = self.engine.load_info.get("adapter", {}).get("weights_sha256")
        self.info = {
            "status": "ready", "model": self.name, "base_revision": base_revision,
            "adapter_sha256": self.fingerprint, "sampling": {**SAMPLING, "presence_penalty": presence_penalty}, "thinking": True,
            "system_fingerprint": system_fingerprint(self.fingerprint or base_revision, presence_penalty),
            "budgets": {"context_tokens": context_tokens, "generation_tokens": generation_tokens,
                        "episode_tokens": None},
            "seed_rule": "uint32_be(sha256(task_id/turn)[:4])",
            "template_sha256": adapter.FILES["chat_template.jinja"],
        }
        if v2:
            from posttraining.sft.v2.acceptance import guard_fallback, implementations, merge_lora, process_pids
            from posttraining.sft.v2.data import head
            from posttraining.sft.v2.kernels import native_recurrent_decode
            guard_fallback()
            self.engine.generation_context = native_recurrent_decode
            with self.engine.generation_context() as native:
                bindings = implementations(native_recurrent=native)
            self.info.update(commit=head(), implementations=bindings, merged_projections=0, device_pids=process_pids())
            if adapter_dir:
                from posttraining.sft.benchmark import PROJECTION_COUNTS
                cfg = self.engine.load_info["adapter"]
                scope = cfg.get("target_scope", "attn")
                expected_count = PROJECTION_COUNTS[scope]
                self.info["target_scope"] = scope
            if unmerged:
                import torch
                projections = [m for m in self.engine.model.modules() if hasattr(m, "lora_A") and hasattr(m, "lora_B")]
                if len(projections) != expected_count or any(
                    p.dtype != torch.float32 for m in projections for p in (m.lora_A, m.lora_B)
                ):
                    raise ValueError(f"Expected {expected_count} active FP32 LoRA projections")
                self.info.update(adapter_mode="unmerged", active_adapter_projections=len(projections))
            elif adapter_dir:
                self.info["merged_projections"] = merge_lora(self.engine.model, cfg["alpha"] / cfg["rank"])
                if self.info["merged_projections"] != expected_count:
                    raise ValueError(f"Expected {expected_count} merged LoRA projections")
        self.log = log
        self.episodes = {}
        self.lock = threading.Lock()

    def complete(self, body, headers, body_sha256):
        task, lease, request_id = (headers.get("X-Student-" + k) for k in ("Task", "Lease", "Request"))
        try:
            cutoff = float(headers["X-Student-Cutoff"])
        except (ValueError, TypeError):
            return rejection("invalid_task_cutoff")
        if not all((task, lease, request_id)) or not math.isfinite(cutoff):
            return rejection("missing_task_identity")
        penalty = self.info["sampling"]["presence_penalty"]
        if (body.get("model") != self.name or body.get("stream") or
                body.get("n", 1) != 1 or body.get("temperature") != SAMPLING["temperature"]):
            return rejection("unexpected_request_configuration")

        if "presence_penalty" in body and (
            type(body["presence_penalty"]) not in (int, float) or body["presence_penalty"] != penalty
        ):
            return rejection("unexpected_request_configuration")

        # All calls to this model share one CUDA engine and manual sampling seed.
        with self.lock:
            episode = self.episodes.setdefault(lease, {"task": task, "turn": 0, "spent": 0})
            if episode["task"] != task:
                return rejection("task_lease_mismatch")
            if episode.get("last_id") == request_id:
                if episode["last_body"] != body_sha256:
                    return rejection("changed_request_on_retry")
                return episode["last_response"]
            episode.setdefault("next_call_index", 1)
            episode["turn"] += 1
            turn = episode["turn"]
            seed = int.from_bytes(hashlib.sha256(f"{task}/{turn}".encode()).digest()[:4], "big")
            audit = {"model": self.name, "task_id": task, "lease": lease, "turn": turn, "seed": seed,
                     "request_id": request_id, "body_sha256": body_sha256,
                     "presence_penalty": penalty, "system_fingerprint": self.info["system_fingerprint"],
                     "spent_before": episode["spent"], "received_at": time.time()}
            if getattr(self, "v2", False):
                audit["expected_input_ids_sha256"] = headers.get("X-Student-Expected-Prefix")
            try:
                response = self.generate(body, episode, cutoff, audit)
            except InputRejected as exc:
                response = rejection(exc.code)
            except Exception as exc:
                audit["engine_error"] = type(exc).__name__
                traceback.print_exc()
                response = 500, {"error": {"type": "student_engine_error", "message": type(exc).__name__}}
            audit["status"] = response[0]
            audit["stop_reason"] = response[1].get("error", {}).get("code")
            audit["spent_after"] = episode["spent"]
            audit["finished_at"] = time.time()
            with self.log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(audit, separators=(",", ":")) + "\n")
            episode.update(last_id=request_id, last_body=body_sha256, last_response=response)
            return response

    def sample(self, ids, limit, eos, cutoff, audit):
        return self.engine.generate(ids, limit, audit["seed"], eos, cutoff=cutoff)

    def generate(self, body, episode, cutoff, audit):
        if time.time() >= cutoff:
            return rejection("task_deadline")
        prompt, prepared = adapter.render(self.tokenizer, body["messages"], body.get("tools", []), thinking=True)
        ids = prompt["input_ids"]
        budgets = self.info["budgets"]
        limit, reason = output_budget(len(ids), episode["spent"], context_tokens=budgets["context_tokens"],
                                     generation_tokens=budgets["generation_tokens"])
        audit.update(prompt_tokens=len(ids), history_reasoning_tokens=prompt["history_reasoning_tokens"],
                     input_ids_sha256=hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode()).hexdigest(),
                     max_new_tokens=limit)
        if "expected_input_ids_sha256" in audit and audit["input_ids_sha256"] != audit["expected_input_ids_sha256"]:
            return rejection("input_prefix_mismatch")
        if reason:
            return rejection(reason)
        if time.time() >= cutoff:
            return rejection("task_deadline")

        eos = sorted(adapter.EOS_IDS)
        stats = self.sample(ids, limit, eos, cutoff, audit)
        generated = stats["generated_ids"]
        episode["spent"] += len(ids) + len(generated)
        audit.update(generated_ids=generated, completion_tokens=len(generated),
                     timing=stats["timing"], peak_allocated_bytes=stats["peak_allocated_bytes"])
        if time.time() >= cutoff:
            return rejection("task_deadline")
        result = adapter.parse_generation(self.tokenizer, generated, eos, True, prepared, limit,
                                          min_call_index=episode["next_call_index"])
        audit["reasoning_tokens"] = result["reasoning_tokens"]
        if result["message"] is None:
            return rejection(result["anomalies"][0])
        message = result["message"]
        calls = message.get("tool_calls")
        if calls:
            # The parser assigns increasing IDs, skipping IDs already in the visible history.
            episode["next_call_index"] = int(calls[-1]["id"].removeprefix("call_")) + 1
        finish = "tool_calls" if calls else "stop"
        usage = {"prompt_tokens": len(ids), "completion_tokens": len(generated),
                 "total_tokens": len(ids) + len(generated),
                 "completion_tokens_details": {"reasoning_tokens": result["reasoning_tokens"]}}
        return 200, {
            "id": "student-" + audit["request_id"], "object": "chat.completion",
            "created": int(time.time()), "model": self.name, "system_fingerprint": self.info["system_fingerprint"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, self.server.student.info)
        elif self.path == "/v1/models":
            self.reply(200, {"object": "list", "data": [{"id": self.server.student.name, "object": "model"}]})
        else:
            self.reply(404, {"error": "unknown_endpoint"})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.reply(404, {"error": "unknown_endpoint"})
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            body = json.loads(raw)
        except (UnicodeError, ValueError):
            self.reply(400, {"error": "invalid_json"})
            return
        self.reply(*self.server.student.complete(body, self.headers, hashlib.sha256(raw).hexdigest()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--v2", action="store_true", help="Audit the input prefix and merge the inference adapter")
    parser.add_argument("--unmerged", action="store_true", help="Keep v2 FP32 LoRA projections active during inference")
    parser.add_argument("--no-episode-token-limit", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--context-tokens", type=int, choices=EVALUATION_CONTEXTS, default=MAX_CONTEXT)
    parser.add_argument("--generation-tokens", type=int, choices=EVALUATION_GENERATIONS, default=MAX_GENERATION)
    parser.add_argument("--presence-penalty", type=float, default=0.0, help="Logit penalty for tokens already generated this turn")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    if args.unmerged and not (args.v2 and args.adapter):
        parser.error("--unmerged requires --v2 and --adapter")
    if not math.isfinite(args.presence_penalty):
        parser.error("--presence-penalty must be finite")
    try:
        validate_generation_budget(args.context_tokens, args.generation_tokens)
    except ValueError as exc:
        parser.error(str(exc))
    os.environ["HF_HUB_OFFLINE"] = "1"
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.student = Student(args.model, args.adapter, args.log, args.context_tokens, args.generation_tokens, v2=args.v2,
                                 unmerged=args.unmerged, presence_penalty=args.presence_penalty)
        print(json.dumps(server.student.info), flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
