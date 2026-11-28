"""Local preparation, target GPU acceptance and gated formal training."""

import argparse
import json
import os
from pathlib import Path

from .data import prepare, run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("prepare", "cpu-check", "accept", "train"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--run", required=True, type=Path)
        if name in {"prepare", "cpu-check"}:
            cmd.add_argument("--l1", required=True, type=Path)
        else:
            cmd.add_argument("--model", required=True, type=Path)
        if name == "cpu-check":
            cmd.add_argument("--inference-python", required=True, type=Path)
        if name == "train":
            cmd.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    root = run_directory(args.run)
    os.environ["HF_HUB_OFFLINE"] = "1"
    if args.action == "prepare":
        report = prepare(root, args.l1)
    elif args.action == "cpu-check":
        from .cpu import run

        report = run(root, args.l1, args.inference_python.absolute())
    elif args.action == "accept":
        from .acceptance import acceptance

        report = acceptance(root, args.model)
    else:
        from .trainer import train

        train(root, args.model, args.resume)
        return
    print(json.dumps({k: v for k, v in report.items() if k not in {"timings", "numerics"}}, indent=2))


if __name__ == "__main__":
    main()
