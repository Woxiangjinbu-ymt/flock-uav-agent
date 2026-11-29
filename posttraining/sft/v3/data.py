"""Assemble, read back, and compare exact-prefix SFT v3 training packs."""

import array
from collections import Counter
from contextlib import ExitStack
import gzip
import json
import sys

from posttraining.sft.adapter import EOS_IDS
from posttraining.sft.history import sha
from posttraining.sft.train import digest
from posttraining.sft.v2.data import RELEASE, Pack, head, require, write_sequence
from posttraining.trajectories.rebuild import packed
from runtime.executor import read_json, save_json
from .dataset import FALLBACK, LIMIT, PACKS, PROMPT_LIMIT, TOKENIZER


def key(ref):
    return ref["session_id"], ref["task_id"], ref["logical_call_id"]


def tree_hashes(folder):
    return {p.relative_to(folder).as_posix(): digest(p) for p in sorted(folder.rglob("*")) if p.is_file()}


class PackWriter:
    def __init__(self, root, stack):
        self.root = root
        self.merge = root / "merge"
        self.merge.mkdir(parents=True)
        self.tokens = stack.enter_context((self.merge / "tokens.u32").open("xb"))
        self.sequences = stack.enter_context((self.merge / "sequences.jsonl").open("xb"))
        compressed = stack.enter_context((root / "train.jsonl.gz").open("xb"))
        self.rows = stack.enter_context(gzip.GzipFile(filename="", mode="wb", fileobj=compressed,
                                                      compresslevel=2, mtime=0))
        self.index = stack.enter_context((root / "index.jsonl").open("xb"))
        self.task = None
        self.previous = []
        self.spans = []
        self.tags = []

    def append(self, ref, line, ids):
        task = key(ref)[:2]
        start = ref["masked_prompt_tokens"]
        if self.spans and (task != self.task or len(self.previous) > start or ids[:len(self.previous)] != self.previous):
            self.flush_sequence()
        number = len(self.tags) + 1
        self.spans.append([number, start, len(ids)])
        self.rows.write(line)
        self.index.write(packed({**ref, "row": number}) + b"\n")
        self.tags.append(ref["categories"])
        self.task, self.previous = task, ids

    def flush_sequence(self):
        if self.spans:
            write_sequence(self.tokens, self.sequences, self.previous, self.spans)
            self.spans = []


def verify_pack(root, allowed):
    """Stream the published representation and reconstruct every individual supervised row."""
    counts, categories = Counter(), Counter()
    scenes, tasks, decisions = set(), set(), set()
    merge = root / "merge"
    tags = read_json(merge / "categories.json")
    with ((merge / "tokens.u32").open("rb") as tokens, (merge / "sequences.jsonl").open("rb") as sequences,
          gzip.open(root / "train.jsonl.gz", "rb") as rows, (root / "index.jsonl").open("rb") as refs):
        for length, spans in map(json.loads, sequences):
            words = array.array("I")
            words.fromfile(tokens, length)
            if sys.byteorder != "little":
                words.byteswap()
            merged = words.tolist()
            require(spans and 0 < length <= FALLBACK + LIMIT and spans[-1][2] == length, "Merge extent")
            task, previous_end = None, 0
            counts["merged_sequences"] += 1
            counts["merged_tokens"] += length
            counts["longest_sequence"] = max(counts["longest_sequence"], length)
            for number, start, end in spans:
                ref, line = json.loads(next(refs)), next(rows)
                sample = json.loads(line)
                ids, labels = sample["input_ids"], sample["labels"]
                identity = key(ref)
                target = end - start
                suffix = ids[start:]
                flags = ref["categories"]
                cap = FALLBACK if "fallback" in flags else PROMPT_LIMIT
                require(identity not in decisions and identity[0] in allowed and task in (None, identity[:2])
                        and number == ref["row"] == len(decisions) + 1 and flags == tags[number-1],
                        f"Duplicate or misplaced decision {number}")
                require(previous_end <= start and 0 < start <= cap and 0 < target <= LIMIT
                        and start == ref["masked_prompt_tokens"] and target == ref["supervised_tokens"]
                        and len(ids) == end and set(sample) == {"input_ids", "labels"}
                        and labels == [-100] * start + suffix and ids == merged[:end] and ids[-1] in EOS_IDS
                        and sha(line) == ref["train_row_sha256"] and sha(packed(ids[:start])) == ref["prompt_ids_sha256"]
                        and sha(packed(suffix)) == ref["target_ids_sha256"], f"Prefix, span or labels differ at {number}")
                require((target > 2048) == ref["over_2048"] == ("over_2048" in flags)
                        and (not ref["receipts_accepted"]) == ("rejected_receipt" in flags), "Category drift")
                thought = ref["supervised_reasoning_tokens"]
                require(0 <= thought < target, "Reasoning token count")
                task, previous_end = identity[:2], end
                scenes.add(identity[0])
                tasks.add(task)
                decisions.add(identity)
                categories.update(flags)
                group = "over_2048" if target > 2048 else "up_to_2048"
                counts[group + "_decisions"] += 1
                counts[group + "_supervised_tokens"] += target
                counts["masked_prompt_tokens"] += start
                counts["supervised_tokens"] += target
                counts["reasoning_tokens"] += thought
                counts["action_or_answer_tokens"] += target - thought
                counts["longest_target"] = max(counts["longest_target"], target)
                counts["longest_prompt"] = max(counts["longest_prompt"], start)
        require(not refs.read(1) and not rows.read(1) and not tokens.read(1)
                and len(tags) == len(decisions) and scenes == allowed, "Incomplete merge coverage or split")
    counts.update(decisions=len(decisions), scenes=len(scenes), tasks=len(tasks))
    return dict(counts), dict(categories)


def assemble(dest, scratch, scenes, source, totals, rejected):
    with (RELEASE / "index.jsonl").open("rb") as stream:
        baseline = {key(ref): ref for ref in map(json.loads, stream)}
    require(len(baseline) == totals["v2_candidates"], "Frozen v2 coverage differs")
    with ExitStack() as stack:
        raw, clean = [PackWriter(dest / name, stack) for name in PACKS]
        for scene in scenes:
            with ((scratch / (scene + ".rows")).open("rb") as lines,
                  (scratch / (scene + ".refs")).open("rb") as refs):
                for line, ref in zip(lines, map(json.loads, refs), strict=True):
                    ids = json.loads(line)["input_ids"]
                    if not ref["over_2048"]:
                        old = baseline.pop(key(ref))
                        require(all(ref[k] == old[k] for k in ("train_row_sha256", "source_row_sha256",
                                "masked_prompt_tokens", "supervised_tokens")), "v2 row bytes differ")
                    raw.append(ref, line, ids)
                    if ref["receipts_accepted"]:
                        clean.append(ref, line, ids)
        require(not baseline and len(raw.tags) + len(rejected) == totals["v2_candidates"] + totals["long_candidates"],
                "Decision accounting differs from sealed source")
        for writer in (raw, clean):
            writer.flush_sequence()
            save_json(writer.merge / "categories.json", writer.tags)
    for name in PACKS:
        root = dest / name
        counts, categories = verify_pack(root, set(scenes))
        save_json(root / "manifest.json", {
            "schema": "flockcue-sft-causal-lm-v1", "split": "expanded_train", "pack": name, "commit": head(),
            "tokenizer": TOKENIZER, "source": source, "generation_limit": LIMIT,
            "prompt_limits": [PROMPT_LIMIT, FALLBACK], "history_policy": "sealed_visible_messages",
            "counts": counts, "categories": categories,
            "files": {p: {"sha256": d, "bytes": (root / p).stat().st_size} for p, d in tree_hashes(root).items()},
        })
        print(f"{dest.name} {name} verified {counts['decisions']} rows", flush=True)


def compare_packs(root):
    removed = Counter()
    following, rejected_turns = 0, set()
    raw_tasks, clean_tasks = set(), set()
    with ((root / PACKS[0] / "index.jsonl").open("rb") as raw,
          (root / PACKS[1] / "index.jsonl").open("rb") as clean):
        clean_rows = map(json.loads, clean)
        kept = 0
        for ref in map(json.loads, raw):
            task = key(ref)[:2]
            raw_tasks.add(task)
            if not ref["receipts_accepted"]:
                removed["decisions"] += 1
                removed["over_2048" if ref["over_2048"] else "up_to_2048"] += 1
                removed["supervised_tokens"] += ref["supervised_tokens"]
                removed["reasoning_tokens"] += ref["supervised_reasoning_tokens"]
                rejected_turns.add((*task, ref["turn"]))
                continue
            kept += 1
            other = next(clean_rows)
            require(other.pop("row") == kept, "Clean release ordering")
            ref.pop("row")
            require(other == ref, "Clean retained row or history differs")
            clean_tasks.add(task)
            following += (*task, ref["turn"] - 1) in rejected_turns
        require(next(clean_rows, None) is None, "Extra clean decisions")
    return {"removed": dict(removed), "identical_kept_rows": kept, "tasks_lost": len(raw_tasks-clean_tasks),
            "identical_kept_immediate_successors_of_removed_turns": following}


class TrainingPack(Pack):
    """Open only the clean release that passed both P1 rebuilds."""

    def __init__(self, folder):
        from itertools import accumulate
        import numpy as np
        from posttraining.sft.v2.data import read_sequences

        self.folder = folder
        self.release_sha256 = digest(folder / "manifest.json")
        require(self.release_sha256 == "802d47b9acf55f51ca6296cf923774acc2de6f8431c4a0298588c24452f49c8c",
                "Expected the accepted clean-4096 release")
        self.manifest = read_json(folder / "manifest.json")
        for path, info in self.manifest["files"].items():
            require(digest(folder / path) == info["sha256"], f"Changed training input {path}")
        self.sequences = read_sequences(folder / "merge")
        self.tags = read_json(folder / "merge/categories.json")
        self.tokens = np.memmap(folder / "merge/tokens.u32", mode="r", dtype="<u4")
        self.offsets = list(accumulate((length for length, _ in self.sequences), initial=0))
        require(self.offsets[-1] == len(self.tokens), "Invalid merged extent")
        with (folder / "index.jsonl").open("rb") as refs:
            self.thought = [r["supervised_reasoning_tokens"] for r in map(json.loads, refs)]
        for offset, (_, spans) in zip(self.offsets, self.sequences):
            for r, a, b in spans:
                part = self.tokens[offset+a:offset+b]
                closes = np.flatnonzero(part == 248069)
                # Empty thoughts have no reasoning tokens under the P1 parser.
                require(len(closes) == 1 and (self.thought[r-1] == 0 or self.thought[r-1] == int(closes[0])),
                        f"Reasoning boundary differs at row {r}")
