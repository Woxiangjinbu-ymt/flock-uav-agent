import json

import pytest

from posttraining.rl.gated_validation import GAIN, paired_wave, terminal


@pytest.mark.parametrize("passed,expected", [(28,False), (29,True)])
def test_a60_uses_net_gain_of_three(passed, expected):
    def wave(ids):
        return {"rows":[{"scene":"s", "task":i, "pass":i in ids} for i in range(60)], "passed":len(ids)}
    baseline = wave(set(range(26)))
    candidate = wave(set(range(1, passed+1)))
    score = paired_wave(baseline, candidate)
    assert score["regressed"] == 1 and (score["net"] >= GAIN) == expected
    candidate["rows"].reverse()
    with pytest.raises(ValueError, match="order"):
        paired_wave(baseline, candidate)


def test_infrastructure_error_waits_for_repair(tmp_path):
    error = tmp_path/"error.json"
    error.write_text(json.dumps({"reason":"Incomplete rollout prefix or actions"}))
    assert terminal(tmp_path) is None
    error.write_text(json.dumps({"reason":"Non-finite GRPO loss"}))
    assert terminal(tmp_path)["stop_reason"] == "Non-finite GRPO loss"
    (tmp_path/"result.json").write_text(json.dumps({"stage":"R2", "effective_steps":13, "stop_reason":"mean_kl"}))
    assert terminal(tmp_path)["effective_steps"] == 13
