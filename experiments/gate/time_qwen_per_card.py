#!/usr/bin/env python3
"""Per-card GPU time of Stage 4's language model, for the overhead section. Same model, adapter and
scoring as score_mss.py (4-bit NF4 with double quantization, bf16 compute, enable_thinking=False,
the answer's opening teacher-forced, two-way softmax over true/false), but each card is timed on its
own -- tokenisation, one forward pass, the softmax -- between torch.cuda.synchronize() calls, and the
probability is kept so the run can be checked against the stored scores. One process per GPU; each
takes the folds given and, per fold, loads that fold's adapter and times its 1,000 test cards.

  CUDA_VISIBLE_DEVICES=3 python3 experiments/gate/time_qwen_per_card.py --base B --folds bird,enron,tpcds --out stack_cur/timing
  python3 experiments/gate/time_qwen_per_card.py --merge --out stack_cur/timing          # -> stack_cur/timing/qwen_card_timing.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import os, sys, json, time, glob, argparse
ap = argparse.ArgumentParser()
ap.add_argument("--base"); ap.add_argument("--folds", default=""); ap.add_argument("--out", required=True)
ap.add_argument("--adapters", default=os.path.join(os.environ.get("RELIC_GPU_WORKDIR", "."), "out")); ap.add_argument("--cards", default="stack_cur/cards_lodo")
ap.add_argument("--limit", type=int, default=0); ap.add_argument("--merge", action="store_true")
a = ap.parse_args()
os.makedirs(a.out, exist_ok=True)
if a.merge:
    rows = [r for f in sorted(glob.glob(os.path.join(a.out, "fold_*.json"))) for r in json.load(open(f))["rows"]]
    ts = sorted(r["seconds"] for r in rows)
    json.dump(dict(n=len(rows), median_s=ts[len(ts) // 2], mean_s=sum(ts) / len(ts), total_s=sum(ts), rows=rows),
              open(os.path.join(a.out, "qwen_card_timing.json"), "w"))
    print(f"{len(rows)} cards: median {ts[len(ts) // 2]:.3f} s, mean {sum(ts) / len(ts):.3f} s, total {sum(ts):.0f} s"); sys.exit(0)
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from peft import PeftModel
from finetune_qwen import force_flash_sdpa
tok = AutoTokenizer.from_pretrained(a.base); force_flash_sdpa()
base = AutoModelForCausalLM.from_pretrained(
    a.base, dtype=torch.bfloat16, device_map={"": 0}, attn_implementation="sdpa",
    quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
                                           bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True))
ft = tok.encode('{"beneficial": true}', add_special_tokens=False); ff = tok.encode('{"beneficial": false}', add_special_tokens=False)
k = next(i for i in range(min(len(ft), len(ff))) if ft[i] != ff[i]); prefix, tid, fid = ft[:k], ft[k], ff[k]
for d in [x for x in a.folds.split(",") if x]:
    path = os.path.join(a.out, f"fold_{d}.json")
    if os.path.exists(path) and not a.limit: print(f"{d}: done already", flush=True); continue
    model = PeftModel.from_pretrained(base, os.path.join(a.adapters, f"qwen3-32b-lodo-{d}")); model.eval()
    cards = [json.loads(l) for l in open(os.path.join(a.cards, f"{d}_test.jsonl"))]
    if a.limit: cards = cards[:a.limit]
    rows, t_fold = [], time.time()
    with torch.no_grad():                            # one untimed warm-up pass: a deployed model stays loaded
        w = tok.apply_chat_template([{"role": "user", "content": cards[0]["prompt"]}], tokenize=True, add_generation_prompt=True, enable_thinking=False) + prefix
        model(input_ids=torch.tensor([w], device="cuda:0"), logits_to_keep=1, use_cache=False); torch.cuda.synchronize()
        for n, c in enumerate(cards, 1):
            torch.cuda.synchronize(); t0 = time.perf_counter()
            ids = tok.apply_chat_template([{"role": "user", "content": c["prompt"]}], tokenize=True,
                                          add_generation_prompt=True, enable_thinking=False) + prefix
            x = torch.tensor([ids], device="cuda:0")
            lg = model(input_ids=x, logits_to_keep=1, use_cache=False).logits[0, -1].float()
            p = float(torch.sigmoid(lg[tid] - lg[fid]))
            torch.cuda.synchronize(); dt = time.perf_counter() - t0
            rows.append(dict(qid=c["qid"], dataset=c["dataset"], tokens=len(ids), seconds=dt, prob=p))
            if n % 100 == 0: print(f"  {d} {n}/{len(cards)}  {sum(r['seconds'] for r in rows) / n:.3f} s/card", flush=True)
    json.dump(dict(fold=d, gpu=torch.cuda.get_device_name(0), rows=rows), open(path if not a.limit else path + ".smoke", "w"))
    print(f"{d}: {len(rows)} cards in {time.time() - t_fold:.0f}s", flush=True)
    base = model.unload(); del model; torch.cuda.empty_cache()
print("TIMING DONE", flush=True)
