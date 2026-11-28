"""Compare archived training prefixes with the pinned tokenizer in the inference environment."""

import argparse
import gzip
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from posttraining.sft.adapter import load_tokenizer, render
from posttraining.sft.history import canonical, sha
from posttraining.sft.supervision import supervise
from runtime.executor import ROOT, read_json, save_json

from .data import RELEASE, TEACHER, Pack, digest, head, require


def replay(folder):
    import transformers

    tokenizer = load_tokenizer()
    result = []
    for wire in read_json(folder / "wires.json"):
        ids = render(tokenizer, wire["messages"], wire["tools"], thinking=True)[0]["input_ids"]
        result.append({"tokens": len(ids), "hash": sha(canonical(ids))})
    save_json(folder / "inference.json", {"transformers": transformers.__version__, "prefixes": result})


def run(root, l1, model_python):
    import transformers

    pack = Pack(root)
    with (RELEASE / "index.jsonl").open() as f:
        index = list(map(json.loads, f))
    # Three distinct train tasks including the longest fallback and a short target.
    longest = max(index, key=lambda r: r["masked_prompt_tokens"] + r["supervised_tokens"])
    chosen = [longest]
    for short in (True, False):
        chosen.append(
            next(
                r
                for r in index
                if r["task_id"] not in {s["task_id"] for s in chosen}
                and (r["supervised_tokens"] <= 50) == short
                and r["logical_call_id"] != "model-1"
            )
        )
    files = read_json(TEACHER / "result.json")["l1_files"]
    tokenizer = load_tokenizer()
    results, wires = [], []
    ids_by_row = {r: (i, a, b) for i, (_, spans) in enumerate(pack.sequences) for r, a, b in spans}
    for ref in chosen:
        sid = ref["session_id"]
        public = l1 / sid / "public.jsonl.gz"
        require(digest(public) == files[sid][public.name], "Public transcript differs")
        with gzip.open(public, "rb") as stream:
            line = next(
                line for line in stream if hashlib.sha256(line).hexdigest() == ref["source_row_sha256"]
            )
        wire = json.loads(line)
        ids, labels, audit = supervise(
            tokenizer, wire["messages"], wire["tools"], wire["target"], context_limit=49152
        )
        i, a, b = ids_by_row[ref["row"]]
        offset = pack.offsets[i]
        require(
            ids == pack.tokens[offset : offset + b].tolist() and labels == [-100] * a + ids[a:],
            "Released row replay",
        )
        results.append(
            {
                "scene": sid,
                "task": ref["task_id"],
                "row": ref["row"],
                "tokens": a,
                "hash": audit["prompt_ids_sha256"],
            }
        )
        wires.append({"messages": wire["messages"], "tools": wire["tools"]})
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        save_json(folder / "wires.json", wires)
        subprocess.run(
            [str(model_python), "-m", "posttraining.sft.v2.cpu", "--replay", str(folder)],
            cwd=ROOT,
            check=True,
        )
        deployed = read_json(folder / "inference.json")
    require(
        deployed["prefixes"] == [{"tokens": r["tokens"], "hash": r["hash"]} for r in results],
        "Inference tokenizer differs from training",
    )
    report = {
        "commit": head(),
        "training_transformers": transformers.__version__,
        "inference_transformers": deployed["transformers"],
        "archived_prefixes": results,
    }
    save_json(root / "cpu-prefixes.json", report)
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--replay", type=Path, required=True)
    replay(cli.parse_args().replay)
