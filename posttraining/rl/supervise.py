"""Attach to a running R2 trainer on Linux and resume at a committed batch boundary."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import subprocess
import time


def recovery_point(run):
    if (run / "result.json").exists():
        return None, "trainer recorded its final result"
    if (run / "supervisor.pause").exists():
        return None, "automatic resume paused by operator"
    if (run / "error.json").exists():
        return None, json.loads((run / "error.json").read_text())["reason"]
    formal = run / "grpo-v1"
    steps = formal / "steps.jsonl"
    history = steps.read_text().splitlines() if steps.exists() else []
    batch = json.loads(history[-1])["batch"] + 1 if history else 1
    folder = formal / f"batch-{batch:03}"
    if not (folder / "sampling.json").exists() and any(folder.glob("*/sample-*")):
        return None, f"batch {batch} sampling interrupted before its receipt; inspect the trajectory seals"
    return batch, "batch can resume from disk"


def process_start(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    # Field 3 is the state, field 22 is the immutable process start time.
    return None if fields[0] == "Z" else fields[19]


def supervise(run, pid):
    with (run / "supervisor.jsonl").open("a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log.seek(0)
        retried = {e["batch"] for line in log if (e := json.loads(line))["event"] == "retry"}

        def record(event, **fields):
            print(json.dumps(dict(time=datetime.now(timezone.utc).isoformat(), event=event, **fields)),
                  file=log, flush=True)

        start = process_start(pid)
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
        if start is None or "posttraining.rl.trainer" not in argv or Path(argv[argv.index("--out") + 1]).resolve() != run:
            raise ValueError("PID does not train this run")
        record("attached", pid=pid)
        while process_start(pid) == start:
            time.sleep(2)

        while True:
            batch, reason = recovery_point(run)
            if batch is None or batch in retried:
                record("stopped", reason=reason if batch is None else f"already retried batch {batch}")
                return
            retried.add(batch)
            record("retry", batch=batch)
            with (run / "campaign.log").open("a") as output:
                child = subprocess.run(["bash", str(run / "run.sh"), "--resume"], cwd=run,
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            record("exited", batch=batch, returncode=child.returncode)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("pid", type=int)
    args = parser.parse_args()
    supervise(args.run.resolve(), args.pid)
