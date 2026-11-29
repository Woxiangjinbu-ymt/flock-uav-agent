"""Replay sealed teacher decisions from the 51 registered training scenes at 4096 tokens."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from posttraining.sft.adapter import FILES, REVISION, load_tokenizer, render
from posttraining.sft.history import InputRejected, canonical, sha
from posttraining.sft.supervision import supervise
from posttraining.sft.train import digest
from posttraining.sft.v2.data import RELEASE, TEACHER, head, require, roles, verify_source
from posttraining.trajectories.context_window import PROMPT_LIMIT
from posttraining.trajectories.pilot import accepted_receipt
from posttraining.trajectories.rebuild import packed
from runtime.executor import ROOT, read_json, save_json

PACKS = ("raw-4096", "clean-4096")
LIMIT = 4096
FALLBACK = 47104
TOKENIZER = {"repository": "Qwen/Qwen3.5-2B", "revision": REVISION, "files": FILES}
tokenizer = lru_cache(maxsize=1)(load_tokenizer)


def frozen_sources():
    v2 = read_json(RELEASE / "manifest.json")
    source = {
        "collection_registration_sha256": digest(TEACHER / "registration.json"),
        "collection_result_sha256": digest(TEACHER / "result.json"),
        "v2_index_sha256": digest(RELEASE / "index.jsonl"),
        "roles_sha256": digest(TEACHER / "scene-roles.csv"),
    }
    require(source["collection_registration_sha256"] == v2["collection_registration_sha256"]
            and source["collection_result_sha256"] == v2["source"]["collection_result_sha256"]
            and source["v2_index_sha256"] == v2["files"]["index.jsonl"]["sha256"]
            and TOKENIZER == v2["tokenizer"], "Frozen source or tokenizer identity differs")
    split = roles()
    scenes = [row["session_id"] for row in split if row["role"] == "train"]
    require(Counter(r["role"] for r in split) == {"train": 51, "internal_validation": 9, "fixed_test": 15}
            and len({r["session_id"] for r in split}) == len(split), "Unexpected split or scene overlap")
    seals = read_json(TEACHER / "result.json")["l1_files"]
    require(set(seals) == set(scenes), "Teacher seals differ from the training allowlist")
    return source, scenes, seals


def replay_scene(scene, l1, checksums, scratch):
    folder = l1 / scene
    require(set(checksums) == {"decisions.jsonl", "episodes.json", "origin.json", "public.jsonl.gz"},
            "Incomplete L1 seal")
    for name, checksum in checksums.items():
        require(digest(folder / name) == checksum, f"Sealed input changed: {scene}/{name}")
    episodes = read_json(folder / "episodes.json")
    tasks = {ep["task_id"]: ep for ep in episodes}
    require(all(ep["scene_id"] == scene for ep in episodes) and len(tasks) == len(episodes), "Episode identity")
    totals = Counter(complete_pass_tasks=sum(e["formal_pass"] and e["archive_complete"] for e in episodes))
    rejected = []
    with (gzip.open(folder / "public.jsonl.gz", "rb") as public,
          (folder / "decisions.jsonl").open("rb") as ledger,
          (scratch / (scene + ".rows")).open("xb") as rows,
          (scratch / (scene + ".refs")).open("xb") as refs):
        for row in map(json.loads, ledger):
            ep = tasks[row["task_id"]]
            require(row["scene_id"] == scene and row["formal_pass"] == ep["formal_pass"]
                    and row["complete_episode"] == ep["archive_complete"], "Decision differs from episode")
            wire_line = None
            if "public_sha256" in row:
                wire_line = next(public)
                require(sha(wire_line) == row["public_sha256"], "Wire bytes differ from sealed decision")
            eligible = row["formal_pass"] and row["complete_episode"] and not row["wire_issues"]
            long = row["projection"] == "sft_overlength" and 2048 < row["target_tokens"] <= LIMIT
            require(row["raw_candidate"] == bool(eligible and row["projection"] == "ok"), "v2 eligibility")
            if long and row["formal_pass"] and not row["complete_episode"]:
                totals["long_in_incomplete_pass_tasks"] += 1
            if not (eligible and (long or row["raw_candidate"])):
                continue
            totals["long_candidates" if long else "v2_candidates"] += 1
            require(wire_line and row["model"] == "deepseek-flash"
                    and row["fingerprint"] == "bc19ba97cbe016479903222bb1578db6", "Teacher identity")
            wire = json.loads(wire_line)
            require(all(map(accepted_receipt, wire["post_action_receipts"])) is row["receipts_accepted"],
                    "Filtered receipt differs from sealed decision")
            window = row["window"]
            fallback = "fallback_prompt_limit" in window
            limit = window.get("fallback_prompt_limit", PROMPT_LIMIT)
            require((not fallback or limit == FALLBACK) and window["tokens"] <= limit, "Prompt budget")
            ref = {"session_id": scene, "task_id": row["task_id"], "logical_call_id": row["logical_call_id"],
                   "turn": row["turn"], "source_row_sha256": row["public_sha256"],
                   "prompt_ids_sha256": window["ids_sha256"]}
            try:
                ids, labels, audit = supervise(tokenizer(), wire["messages"], wire["tools"], wire["target"],
                                              context_limit=limit + LIMIT, generation_limit=LIMIT)
            except InputRejected as exc:
                if not long or exc.code not in {"sft_decode", "sft_calls", "sft_text", "sft_arguments"}:
                    raise
                prompt, _ = render(tokenizer(), wire["messages"], wire["tools"], thinking=True)
                require(sha(canonical(prompt["input_ids"])) == window["ids_sha256"], "Rejected turn prefix")
                rejected.append({**ref, "target_tokens": row["target_tokens"], "code": exc.code, "detail": str(exc)})
                continue
            count, start = audit["supervised_tokens"], audit["masked_prompt_tokens"]
            require(audit["prompt_ids_sha256"] == window["ids_sha256"] and start == window["tokens"]
                    and count == row["target_tokens"] and long == (count > 2048), "Teacher replay mismatch")
            line = packed({"input_ids": ids, "labels": labels}) + b"\n"
            flags = {"rejected_receipt": not row["receipts_accepted"], "initial_pass": row["initial_pass"],
                     "short": count <= 50, "late": row["late"], "fallback": fallback, "over_2048": long}
            ref.update(train_row_sha256=sha(line), masked_prompt_tokens=start, supervised_tokens=count,
                       supervised_reasoning_tokens=audit["supervised_reasoning_tokens"],
                       target_ids_sha256=audit["target_ids_sha256"], receipts_accepted=row["receipts_accepted"],
                       over_2048=long, categories=[k for k, active in flags.items() if active] or ["other"])
            rows.write(line)
            refs.write(packed(ref) + b"\n")
        require(not public.read(1), "Unmatched public records")
    return dict(totals), rejected


def build(destination, l1, workers):
    from .data import assemble
    source, scenes, seals = frozen_sources()
    with TemporaryDirectory(dir=destination.parent) as tmp:
        scratch = Path(tmp)
        totals = Counter()
        rejected = []
        with ProcessPoolExecutor(max_workers=workers) as pool:
            jobs = [pool.submit(replay_scene, s, l1, seals[s], scratch) for s in scenes]
            for i, job in enumerate(jobs, 1):
                counts, skipped = job.result()
                totals.update(counts)
                rejected.extend(skipped)
                print(f"{destination.name} replay {i}/51, {totals['v2_candidates'] + totals['long_candidates']} candidates", flush=True)
        require(totals["complete_pass_tasks"] == 901 and totals["v2_candidates"] == 11060,
                "Sealed source population differs")
        destination.mkdir()
        save_json(destination / "selection.json", {"source": source, "commit": head(), "counts": dict(totals),
                                                   "replay_rejections": rejected, "verified_l1_files": 4 * len(scenes)})
        assemble(destination, scratch, scenes, source, totals, rejected)


def main():
    from .data import compare_packs, tree_hashes
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--l1", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    out = args.output.resolve()
    require(not out.is_relative_to(ROOT) and args.workers > 0 and not out.exists(),
            "Provide a new release directory outside the checkout and a positive worker count")
    verify_source()
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".p1-build-") as tmp:
        first, second = (Path(tmp) / name for name in ("first", "second"))
        for dest in (first, second):
            build(dest, args.l1.resolve(), args.workers)
        first_hashes, second_hashes = map(tree_hashes, (first, second))
        require(first_hashes == second_hashes, "Independent CPU builds differ")
        paired = compare_packs(first)
        verify_source()
        save_json(first / "acceptance.json",
                  {"commit": head(), "independent_cpu_builds": 2, "first_sha256": first_hashes,
                   "second_sha256": second_hashes, "paired": paired,
                   "internal_validation_overlap": 0, "fixed_test_overlap": 0})
        os.rename(first, out)
    print(f"Accepted both packs: {out}", flush=True)


if __name__ == "__main__":
    main()
