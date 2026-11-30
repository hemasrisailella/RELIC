#!/usr/bin/env python3
"""Score the SQL Server Qwen3-32B finetune on held-out cards -> P(beneficial) per query.

Everything that shapes the input matches training exactly, because a mismatch here would
silently score a different task:
  * cards come from finetune_mss.build_cards (the training builder), via
    `finetune_mss.py --build-cards-only --split test`;
  * the base model is loaded as in training: 4-bit NF4 WITH double quantization (the
    adapter was trained on those weights), bf16 compute, force_flash_sdpa, no mask;
  * the prompt is rendered with enable_thinking=False (empty <think></think> block).
Like oss_logprob.py it teacher-forces '{"beneficial": ' and takes a two-way softmax over
the true/false token logits. oss_logprob.py itself is not used: it reads the PostgreSQL
column profiles, loads without double quantization and builds cards its own way.

  # one process per GPU, then merge
  CUDA_VISIBLE_DEVICES=3 python3 experiments/gate/score_qwen.py --base B --adapter A --shard 0 --nshards 2
  CUDA_VISIBLE_DEVICES=4 python3 experiments/gate/score_qwen.py --base B --adapter A --shard 1 --nshards 2
  python3 experiments/gate/score_qwen.py --merge --nshards 2
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json, time, glob, argparse
HERE = os.path.dirname(os.path.abspath(__file__))
pass
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("--base")
ap.add_argument("--adapter")
ap.add_argument("--cards", default=_loc(_OLD_HERE, "cards_mss_test.jsonl"))
ap.add_argument("--shard", type=int, default=0)
ap.add_argument("--nshards", type=int, default=1)
ap.add_argument("--out-prefix", default=_loc(_OLD_HERE, "llm_scores_mss"))
ap.add_argument("--merge", action="store_true")
a = ap.parse_args()

cards = [json.loads(l) for l in open(a.cards)]

if a.merge:
    import classification_metrics as T
    probs = {}
    for k in range(a.nshards):
        probs.update(json.load(open(f"{a.out_prefix}.part{k}.json"))["probs"])
    missing = [c["idx"] for c in cards if str(c["idx"]) not in probs]
    if missing:
        raise SystemExit(f"{len(missing)} cards unscored, e.g. {missing[:3]}")
    yt = np.array([c["label"] for c in cards])
    ps = np.array([probs[str(c["idx"])] for c in cards])
    mt = T.metrics(yt, (ps >= 0.5).astype(int), ps)        # the tree's metric definitions
    secs = sum(json.load(open(f"{a.out_prefix}.part{k}.json"))["seconds"] for k in range(a.nshards))
    out = dict(metrics=mt, n=len(cards), seconds_per_card=secs / len(cards),
               rows=[dict(idx=c["idx"], dataset=c["dataset"], index_state=c["index_state"],
                          qid=c["qid"], label=c["label"], prob=probs[str(c["idx"])])
                     for c in cards])
    json.dump(out, open(f"{a.out_prefix}.json", "w"), indent=1)
    print("  ".join(f"{k} {v:.3f}" for k, v in mt.items() if isinstance(v, float)))
    print(f"confusion tn {mt['tn']} fp {mt['fp']} fn {mt['fn']} tp {mt['tp']}   "
          f"{secs / len(cards):.2f} s/card   -> {a.out_prefix}.json")
    sys.exit(0)

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from peft import PeftModel
from finetune_qwen import force_flash_sdpa

mine = cards[a.shard::a.nshards]
tok = AutoTokenizer.from_pretrained(a.base)
force_flash_sdpa()
model = AutoModelForCausalLM.from_pretrained(
    a.base, dtype=torch.bfloat16, device_map={"": 0}, attn_implementation="sdpa",
    quantization_config=BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True))
model = PeftModel.from_pretrained(model, a.adapter)
model.eval()

ft = tok.encode('{"beneficial": true}', add_special_tokens=False)
ff = tok.encode('{"beneficial": false}', add_special_tokens=False)
k = next(i for i in range(min(len(ft), len(ff))) if ft[i] != ff[i])
prefix, tid, fid = ft[:k], ft[k], ff[k]
print(f"shard {a.shard}/{a.nshards}: {len(mine)} cards; true={tok.decode([tid])!r} "
      f"false={tok.decode([fid])!r} prefix_len={k}", flush=True)

probs, t0 = {}, time.time()
with torch.no_grad():
    for n, c in enumerate(mine, 1):
        ids = tok.apply_chat_template([{"role": "user", "content": c["prompt"]}],
                                      tokenize=True, add_generation_prompt=True,
                                      enable_thinking=False) + prefix
        x = torch.tensor([ids], device="cuda:0")
        lg = model(input_ids=x, logits_to_keep=1, use_cache=False).logits[0, -1].float()
        probs[c["idx"]] = float(torch.sigmoid(lg[tid] - lg[fid]))  # 2-way softmax
        if n % 100 == 0:
            print(f"  {n}/{len(mine)}  {(time.time() - t0) / n:.2f} s/card", flush=True)
json.dump({"probs": probs, "seconds": time.time() - t0},
          open(f"{a.out_prefix}.part{a.shard}.json", "w"))
print(f"shard {a.shard} done: {len(mine)} cards in {time.time() - t0:.0f}s", flush=True)
