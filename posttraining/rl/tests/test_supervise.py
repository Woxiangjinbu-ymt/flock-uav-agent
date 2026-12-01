import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from posttraining.rl.supervise import recovery_point


def test_resume_only_at_a_sample_boundary(tmp_path):
    batch = tmp_path / "grpo-v1/batch-002"
    batch.mkdir(parents=True)
    (batch.parent / "steps.jsonl").write_text('{"batch":1,"step":0}\n')
    assert recovery_point(tmp_path)[0] == 2
    (batch / "task/sample-0").mkdir(parents=True)
    assert recovery_point(tmp_path)[0] is None
    (batch / "sampling.json").write_text("{}")
    assert recovery_point(tmp_path)[0] == 2
    (tmp_path / "error.json").write_text('{"reason":"Non-finite GRPO loss"}')
    assert recovery_point(tmp_path) == (None, "Non-finite GRPO loss")


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux trainer attachment")
def test_exit_starts_only_one_resume(tmp_path):
    (tmp_path / "run.sh").write_text('echo "$1" >> invocations\nexit 1\n')
    script = Path(__file__).resolve().parents[1] / "supervise.py"
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", "posttraining.rl.trainer",
                           "--out", str(tmp_path)], stdin=subprocess.PIPE) as trainer:
        with subprocess.Popen([sys.executable, str(script), str(tmp_path), str(trainer.pid)]) as guard:
            import time
            try:
                for _ in range(100):
                    log = tmp_path / "supervisor.jsonl"
                    if log.exists() and log.stat().st_size:
                        break
                    time.sleep(.05)
            finally:
                trainer.stdin.close()
            assert guard.wait(timeout=10) == 0
    assert (tmp_path / "invocations").read_text().splitlines() == ["--resume"]
    events = [json.loads(line)["event"] for line in log.read_text().splitlines()]
    assert events == ["attached", "retry", "exited", "stopped"]
