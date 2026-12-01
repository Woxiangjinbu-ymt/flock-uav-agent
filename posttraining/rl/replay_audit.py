"""Factor the sealed R1 log-probability difference by weights and forward path."""
import argparse
from pathlib import Path

import torch

from posttraining.inference.cuda import PresencePenaltyLogitsProcessor
from posttraining.rl.objective import TEMPERATURE, action_logps, active_samples, decisions
from posttraining.rl.r0_merge_audit import WEIGHTS
from posttraining.sft.adapter import REVISION
from posttraining.sft.benchmark import load_text_model
from posttraining.sft.checkpoint import load_adapter
from posttraining.sft.v2.acceptance import idle_gpu, machine, merge_lora
from posttraining.sft.v2.data import digest, head, require
from posttraining.sft.v2.kernels import native_recurrent_decode
from runtime.executor import read_json, save_json


def cached(model, ids, start):
    """Force the sealed continuation after observing its unforced sampling score."""
    tokens = ids[0, start:]
    values = []
    def force(input_ids, scores):
        target = tokens[len(values):len(values)+1]
        values.append((scores[0]/TEMPERATURE).log_softmax(-1).gather(0,target))
        return torch.full_like(scores, -torch.inf).scatter_(1,target.view(1,1),0.)
    prompt = ids[:, :start]
    with native_recurrent_decode():
        result = model.generate(input_ids=prompt, attention_mask=torch.ones_like(prompt), do_sample=False,
                                logits_processor=[PresencePenaltyLogitsProcessor(start,1.5), force],
                                max_new_tokens=len(tokens), eos_token_id=None, disable_compile=True)
    require(torch.equal(result,ids), "Forced token sequence differs")
    return torch.cat(values)


def stats(delta):
    a = delta.abs()
    return dict(max_abs=a.max().item(), p95=a.quantile(.95).item(), over_015=int((a>.15).sum()),
                over_008=int((a>.08).sum()))


@torch.inference_mode()
def main(args):
    smoke = read_json(args.seal)
    rows = []
    for s,_ in active_samples(smoke["groups"]):
        require(digest(Path(s["requests"])) == s["requests_sha256"], "Sealed rollout changed")
        for turn,(prompt,tokens,old) in enumerate(decisions(s["requests"],s["lease"],s["task"]),1):
            rows.append((dict(task=s["task"],sample=s["index"],turn=turn,start=len(prompt)),
                         torch.tensor([prompt+tokens],device="cuda"),torch.tensor(old)))
    old = torch.cat([v for _,_,v in rows])
    require(len(old)==smoke["replayed_tokens"], "Different replay population")
    env=machine()
    idle_gpu(env)
    model=load_text_model(args.model).eval()
    cfg=load_adapter(model,args.adapter,REVISION)
    require(cfg["weights_sha256"]==WEIGHTS, "Different initial policy")
    vectors = {"recorded":old}
    report=dict(commit=head(),seal=digest(args.seal),weights=WEIGHTS, tokens=len(old),requests=len(rows),
                comparisons={},worst={})
    def record(key, v):
        vectors[key]=v
        report["comparisons"][key]={k:stats(v-other) for k,other in vectors.items() if k!=key}
        report["worst"][key]=v[worst].item()
        save_json(args.output,report)
    full = torch.cat([action_logps(model,ids,info["start"]).cpu() for info,ids,_ in rows])
    worst=int((full-old).abs().argmax())
    require(abs((full-old).abs().max().item()-smoke["max_abs_log_ratio"]) < 1e-5, "Did not reproduce sealed maximum")
    at=0
    for info,ids,v in rows:
        if at<=worst<at+len(v):
            report["location"]={**info,"token_offset":worst-at,"token_id":int(ids[0,info["start"]+worst-at])}
        at+=len(v)
    report["worst"]["recorded"]=old[worst].item()
    record("full_unmerged",full)
    # Same model loaded twice so the merged and unfused paths can follow exactly the same action tokens.
    merged=load_text_model(args.model).eval()
    load_adapter(merged,args.adapter,REVISION)
    require(merge_lora(merged,cfg["alpha"]/cfg["rank"])==186, "Unexpected merged projection count")
    record("full_merged",torch.cat([action_logps(merged,ids,i["start"]).cpu() for i,ids,_ in rows]))
    for key,m in (("cached_merged",merged),("cached_unmerged",model)):
        record(key,torch.cat([cached(m,ids,i["start"]).cpu() for i,ids,_ in rows]))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for k in ("model","adapter","seal","output"):
        parser.add_argument("--"+k,type=Path,required=True)
    main(parser.parse_args())
