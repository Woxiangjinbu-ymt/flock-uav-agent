from types import SimpleNamespace

import torch
from torch import nn

from posttraining.rl.objective import action_logps
from posttraining.rl.v2.prefix_replay import action_logps_merged, merge_decisions


class Backbone(nn.Module):
    def __init__(self):
        super().__init__()
        self.embedding = nn.Embedding(8, 6)

    def forward(self, input_ids, **kwargs):
        return SimpleNamespace(last_hidden_state=self.embedding(input_ids).cumsum(dim=1))


def test_merging_splits_on_changed_context_and_resets_presence_each_turn():
    turns = [([1, 2], [3, 3], [-1, -2]), ([1, 2, 3, 3, 4], [3, 2], [-3, -4]),
             ([2, 3, 3, 4, 3, 2], [1], [-5])]
    groups = list(merge_decisions(turns))
    assert [spans for _, spans in groups] == [[(2, 4, [-1, -2]), (5, 7, [-3, -4])], [(6, 7, [-5])]]
    torch.manual_seed(123)
    model = nn.Module()
    model.model = Backbone()
    model.lm_head = nn.Linear(6, 8)
    single = torch.cat([action_logps(model, torch.tensor([p+t]), len(p)) for p,t,_ in turns])
    merged = torch.cat([action_logps_merged(model, torch.tensor([ids]), spans) for ids,spans in groups])
    torch.testing.assert_close(merged, single, rtol=0, atol=1e-5)
    params = tuple(model.parameters())
    for a,b in zip(torch.autograd.grad(single.sum(), params), torch.autograd.grad(merged.sum(), params)):
        torch.testing.assert_close(a, b)
