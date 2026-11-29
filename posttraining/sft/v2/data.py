"""Build and verify the exact-prefix representation of the frozen Raw release."""

import array
import csv
import fcntl
import gzip
import hashlib
import json
import random
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from posttraining.sft.adapter import EOS_IDS, REVISION
from posttraining.sft.train import digest
from runtime.executor import ROOT, read_json, save_json

RELEASE = ROOT / "datasets/sft/qwen35-2b-teacher-collection-v2"
TEACHER = ROOT / "datasets/teacher/teacher-collection-v2"
TRAIN_SHA = "25fa85bd02710debf301d50e9d6e3b7bbbb49f8cc7c4d085bc45b5732b53f926"
TOKEN_SHA = "2f20a6495ecd417be17c3e5adb26c6a63249991249517c3b345db498049ba3a9"
SPAN_SHA = "c7cc0bacf528d7b03517a633b80ad7b849a3dccc7cc648f3afcc513eb6d7957e"
CATEGORY_SHA = "a55297408cc9203619f200806f6649a42a96b0d9d1dbff6bdd6993ef2fc86aba"
FILES = ("tokens.u32", "sequences.jsonl", "categories.json")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def packed(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def head():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def verify_source():
    scopes = ("flockcue", "runtime", "simulation", "posttraining")
    changes = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", *scopes], cwd=ROOT
    )
    require(not changes, "Commit the executable sources before a registered run")


def run_directory(path):
    path = Path(path).resolve()
    require(not path.is_relative_to(ROOT), "Use a run directory outside the checkout")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def exclusive(root):
    with (root / ".v2.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def roles():
    path = TEACHER / "scene-roles.csv"
    require(digest(path) == read_json(TEACHER / "registration.json")["roles_sha256"], "Scene role hash")
    with path.open() as stream:
        return list(csv.DictReader(stream))


def evidence(l1, manifest):
    result = TEACHER / "result.json"
    require(digest(result) == manifest["source"]["collection_result_sha256"], "Collection result hash")
    sources = read_json(result)["l1_files"]
    entries = {}
    for role in roles():
        if role["role"] != "train":
            continue
        sid = role["session_id"]
        path = l1 / sid / "decisions.jsonl"
        require(digest(path) == sources[sid][path.name], f"L1 decisions hash: {sid}")
        with path.open() as stream:
            for row in map(json.loads, stream):
                if row["raw_candidate"]:
                    key = sid, row["task_id"], row["logical_call_id"]
                    require(
                        key not in entries
                        and row["scene_id"] == sid
                        and row["formal_pass"]
                        and row["complete_episode"]
                        and row["model"] == "deepseek-flash"
                        and row["fingerprint"] == "bc19ba97cbe016479903222bb1578db6",
                        f"L1 identity: {key}",
                    )
                    entries[key] = row
    return entries


def write_sequence(tokens, index, ids, spans):
    words = array.array("I", ids)
    require(words.itemsize == 4, "Expected uint32")
    if sys.byteorder != "little":
        words.byteswap()
    words.tofile(tokens)
    index.write(packed([len(ids), spans]) + b"\n")


def build(directory, l1):
    manifest = read_json(RELEASE / "manifest.json")
    require(
        manifest["pack"] == "raw"
        and manifest["tokenizer"]["revision"] == REVISION
        and manifest["files"]["train.jsonl.gz"]["sha256"] == TRAIN_SHA,
        "Unexpected release",
    )
    for name, meta in manifest["files"].items():
        require(digest(RELEASE / name) == meta["sha256"], f"Release hash: {name}")
    entries = evidence(l1, manifest)
    tags, previous, spans = [], [], []
    last_task = None
    with (
        (directory / FILES[0]).open("wb") as tokens,
        (directory / FILES[1]).open("wb") as index,
        gzip.open(RELEASE / "train.jsonl.gz", "rb") as raw,
        (RELEASE / "index.jsonl").open("rb") as refs,
    ):
        for n, (line, ref) in enumerate(zip(raw, map(json.loads, refs), strict=True), 1):
            task = ref["session_id"], ref["task_id"]
            row = entries.pop((*task, ref["logical_call_id"]))
            require(
                ref["row"] == n
                and hashlib.sha256(line).hexdigest() == ref["train_row_sha256"]
                and ref["source_row_sha256"] == row["public_sha256"],
                f"Row identity: {n}",
            )
            sample = json.loads(line)
            ids, labels = sample["input_ids"], sample["labels"]
            start, count = ref["masked_prompt_tokens"], ref["supervised_tokens"]
            require(
                0 < start < len(ids) == start + count
                and ids[-1] in EOS_IDS
                and labels == [-100] * start + ids[start:]
                and row["target_tokens"] == count
                and hashlib.sha256(packed(ids[:start])).hexdigest() == row["window"]["ids_sha256"],
                f"Invalid supervision or visible prefix: {n}",
            )
            if spans and (task != last_task or ids[: len(previous)] != previous):
                write_sequence(tokens, index, previous, spans)
                spans = []
            require(not spans or len(previous) <= start, f"Overlapping targets: {n}")
            spans.append([n, start, len(ids)])
            flags = {
                "rejected_receipt": not row["receipts_accepted"],
                "initial_pass": row["initial_pass"],
                "short": count <= 50,
                "late": row["late"],
                "fallback": "fallback_prompt_limit" in row["window"],
            }
            tags.append([name for name, active in flags.items() if active] or ["other"])
            previous, last_task = ids, task
        write_sequence(tokens, index, previous, spans)
    require(not entries and len(tags) == 11060, "Incomplete decision coverage")
    save_json(directory / FILES[2], tags)
    hashes = {name: digest(directory / name) for name in FILES}
    require(
        hashes[FILES[0]] == TOKEN_SHA and hashes[FILES[1]] == SPAN_SHA,
        "Merged data differ from audited release",
    )
    return hashes


def prepare(root, l1):
    with exclusive(root), TemporaryDirectory(dir=root) as tmp:
        first, second = [Path(tmp) / name for name in ("first", "second")]
        first.mkdir()
        second.mkdir()
        hashes = build(first, l1)
        require(build(second, l1) == hashes, "Independent builds differ")
        seqs = read_sequences(first)
        schedules = [list(updates(seqs, epoch)) for epoch in range(2)]
        report = {
            "commit": head(),
            "release": TRAIN_SHA,
            "files": hashes,
            "independent_builds": 2,
            "sequences": len(seqs),
            "tokens": sum(n for n, _ in seqs),
            "updates": list(map(len, schedules)),
            "categories": dict(Counter(tag for tags in read_json(first / FILES[2]) for tag in tags)),
        }
        save_json(first / "manifest.json", report)
        if (root / "merge").exists():
            require(Pack(root).manifest == report, "Existing merge belongs to another run")
        else:
            first.rename(root / "merge")
        return report


def read_sequences(directory):
    with (directory / FILES[1]).open() as stream:
        return list(map(json.loads, stream))


def updates(sequences, epoch, minimum=16):
    order = list(range(len(sequences)))
    random.Random(123 + epoch).shuffle(order)
    group, count = [], 0
    for idx in order:
        group.append(idx)
        count += len(sequences[idx][1])
        if count >= minimum:
            yield group
            group, count = [], 0
    if group:
        yield group


class Pack:
    def __init__(self, root):
        import numpy as np

        directory = root / "merge"
        self.manifest = read_json(directory / "manifest.json")
        require(
            self.manifest["commit"] == head()
            and self.manifest["release"] == TRAIN_SHA
            and self.manifest["independent_builds"] == 2,
            "Merge identity differs",
        )
        hashes = {name: digest(directory / name) for name in FILES}
        require(
            hashes == self.manifest["files"]
            and hashes[FILES[0]] == TOKEN_SHA
            and hashes[FILES[1]] == SPAN_SHA
            and hashes[FILES[2]] == CATEGORY_SHA,
            "Merge contents differ",
        )
        self.sequences = read_sequences(directory)
        self.tags = read_json(directory / FILES[2])
        self.tokens = np.memmap(directory / FILES[0], mode="r", dtype="<u4")
        self.offsets = [0]
        for length, _ in self.sequences:
            self.offsets.append(length + self.offsets[-1])
        require(self.offsets[-1] == len(self.tokens), "Invalid sequence offsets")

    def ids(self, idx, device):
        import torch

        part = self.tokens[self.offsets[idx] : self.offsets[idx + 1]]
        return torch.from_numpy(part.astype("int64")).to(device).unsqueeze(0)
