"""Run four isolated simulator replicas against the same unmerged policy."""

from concurrent.futures import ProcessPoolExecutor
import hashlib
from http.server import ThreadingHTTPServer
import json
import multiprocessing
from pathlib import Path
import queue
import threading
import time

from posttraining.inference import FALLBACK_CONTEXT, SAMPLING
from posttraining.inference.server import Handler, Student
from posttraining.rl.objective import GROUP, decisions
from posttraining.rl.r0_merge_audit import cache_lora_bf16
from posttraining.sft.benchmark import PROJECTION_COUNTS
from posttraining.sft.v2.data import digest, packed, require
from posttraining.sft.adapter import render
from posttraining.trajectories.rebuild import blob, rows
from runtime import executor as rt, parallel
from runtime.student_validation import launch_settings, same_or_save

SAMPLER = {**SAMPLING, "top_k": 0, "top_p": 1.0}
ROLLOUT = dict(adapter_mode="unmerged_bf16_cache", active_adapter_projections=PROJECTION_COUNTS["attn_mlp"],
               merged_projections=0)


class RolloutStudent(Student):
    def sample(self, ids, limit, eos, cutoff, audit):
        key = f"grpo-v1/{self.batch}/{audit['task_id']}/{self.index}/{audit['turn']}"
        seed = int.from_bytes(hashlib.sha256(key.encode()).digest()[:4], "big")
        stats = self.engine.generate(ids, limit, seed, eos, cutoff=cutoff, sampling=SAMPLER, record_logprobs=True)
        audit.update(seed=seed, sample_index=self.index, prompt_ids=ids, sample_logprobs=stats.pop("sample_logprobs"))
        return stats


def initial_state(state):
    fields = ("id", "position", "home_position", "status", "heading", "battery_level")
    return rt.digest(packed({k: [{f:e[f] for f in fields if f in e} for e in sorted(state[k],key=lambda x:x["id"])]
                             for k in ("drones","targets","obstacles")}))


def thinking_tokens(event):
    count = event.get("reasoning_tokens")
    if count is not None:
        return count
    ids = event.get("generated_ids", [])
    return ids.index(248069) if 248069 in ids else len(ids)


def verify_prefixes(logs, attempt, tokenizer):
    deadline_prefixes = {}
    for event in logs:
        actual = event.get("input_ids_sha256")
        if (actual is None and event["status"] == 422 and event["stop_reason"] == "task_deadline"
                and "prompt_tokens" not in event and "generated_ids" not in event):
            # The deadline check ran before tokenization. verify_scene has checked the wire archive's seal.
            archive, = (attempt/"agent-traces/modelio").glob("*.jsonl")
            for record in rows(archive):
                if record["kind"] != "http_request":
                    continue
                encoded = record["data"]["body"]
                if encoded["sha256"] == event["body_sha256"]:
                    body = json.loads(blob(encoded))
                    prompt, _ = render(tokenizer, body["messages"], body.get("tools", []), thinking=True)
                    actual = rt.digest(packed(prompt["input_ids"]))
                    deadline_prefixes[event["request_id"]] = actual
                    break
        if actual is None or actual != event["expected_input_ids_sha256"]:
            return False, deadline_prefixes
    return True, deadline_prefixes


def initialize(lock, model, adapter):
    global student
    parallel.STARTUP_LOCK = lock
    student = RolloutStudent(model, adapter, None, 65536, 4096, v2=True, unmerged=True, presence_penalty=1.5)
    cached = cache_lora_bf16(student.engine.model)
    require(cached == student.info["active_adapter_projections"] == ROLLOUT["active_adapter_projections"]
            and student.info["merged_projections"] == 0, "Expected an unmerged 186-projection rollout")
    student.info["system_fingerprint"] += f":{ROLLOUT['adapter_mode']}:T=0.6:top_k=0:top_p=1"
    student.info.update(sampling={**SAMPLER, "presence_penalty":1.5}, **ROLLOUT,
                        seed_rule="sha256(grpo-v1/batch/task/sample/turn)[:4]")


def rollout(out, plan, scene, index, batch):
    rt.use_stage(out)
    task = scene["tasks"][0]["id"]
    lane = out / task / f"sample-{index}"
    attempt = lane / "attempt"
    path = lane / "requests.jsonl"
    identity = dict(checkpoint=student.info["adapter_sha256"], plan=digest(out/"plan.json"), index=index, batch=batch)
    if not (attempt/"complete.json").exists():
        # A dispatched, interrupted trial retains its evidence and must not silently be sampled again.
        require(not lane.exists(), f"Incomplete rollout at {lane}")
        attempt.mkdir(parents=True)
        student.log, student.index, student.batch = path, index, batch
        student.episodes.clear()
        rt.save_json(lane/"provider.json", student.info)
        rt.save_json(lane/"manifest.json", {"identity_sha256":rt.digest(packed(identity))})
        with ThreadingHTTPServer(("127.0.0.1",0), Handler) as http:
            http.student = student
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                settings = launch_settings(f"http://127.0.0.1:{http.server_port}/v1", "sft", FALLBACK_CONTEXT)
                settings["audit_student_prefix"] = True
                rt.save_json(lane/"agent-settings.json",settings)
                record = parallel.run_scene(rt,lane,plan,scene,attempt,"local-student",threading.Event(),queue.SimpleQueue())
                require(record["status"] == "completed", f"Rollout failed: {record['error']}")
            finally:
                http.shutdown()
                thread.join()
    require(rt.read_json(lane/"manifest.json")["identity_sha256"] == rt.digest(packed(identity)), "Rollout source changed")
    row, = parallel.verify_scene(rt,lane,plan,scene,{"directory":"attempt"})
    lease = rt.read_json(attempt/(task+".window.json"))["lease"]
    n = sum(len(tokens) for _,tokens,_ in decisions(path,lease,task))
    logs = [json.loads(line) for line in path.read_text().splitlines()]
    prefix_ok, deadline_prefixes = verify_prefixes(logs, attempt, student.tokenizer)
    errors = {x["stop_reason"] for x in logs if x["status"] == 422}
    terminal = row["job_id"] in parallel.terminal_http_jobs(attempt)
    window = rt.read_json(attempt/(task+".window.json"))
    close = rt.read_json(attempt/(task+".barrier.json"))
    sample = dict(scene=scene["id"],task=task,index=index,lease=lease,tokens=n,requests=str(path),requests_sha256=digest(path),
                  snapshot_sha256=initial_state(rt.read_json(attempt/(task+".before.json"))),
                  scene_seal=digest(attempt/"complete.json"),reward=int(row["task_pass"] and not terminal and not row["agent_timed_out"]),
                  sim_pass=row["task_pass"],timeout=row["agent_timed_out"],truncated="generation_truncated" in errors,
                  format_error=bool({"tool_arguments","malformed_thinking"} & errors),turns=len(logs),
                  prefix_ok=prefix_ok,
                  clean_fail=not(row["task_pass"] or terminal or row["agent_timed_out"] or row["agent_error"]),
                  thinking_tokens=sum(map(thinking_tokens,logs)),wall_seconds=close["closed_at"]-window["opened_at"])
    if deadline_prefixes:
        sample["deadline_prefixes_from_wire"] = deadline_prefixes
    same_or_save(lane/"rollout.json",sample)
    return sample


def sample_groups(out, plan, model, adapter, batch):
    ctx = multiprocessing.get_context("spawn")
    groups = []
    with ProcessPoolExecutor(GROUP, mp_context=ctx, initializer=initialize, initargs=(ctx.Lock(),model,adapter)) as pool:
        for scene in plan["sessions"]:
            jobs = [pool.submit(rollout,out,plan,scene,i,batch) for i in range(GROUP)]
            group = [j.result() for j in jobs]
            require(len({s["snapshot_sha256"] for s in group}) == 1 and len({s["lease"] for s in group}) == GROUP,
                    "Replicas need identical physical starts and independent leases")
            require(all(s["prefix_ok"] and s["tokens"] > 0 for s in group), "Incomplete rollout prefix or actions")
            groups.append(group)
            print("rewards", scene["tasks"][0]["id"], [s["reward"] for s in group], flush=True)
    return groups
