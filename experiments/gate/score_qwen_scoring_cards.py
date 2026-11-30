#!/usr/bin/env python3
"""Score the cards without the sampled selectivity (cards_nosel.py) with the EXISTING adapters -- no
retraining. Model, adapter loading and scoring are score_mss.py's (4-bit NF4 with double quantization,
bf16 compute, enable_thinking=False, '{"beneficial": ' teacher-forced, two-way softmax over true/false);
like score_timing.py, the base model is loaded once per GPU and each job's adapter is swapped in.

Jobs: <d> = fold d's adapter (out/qwen3-32b-lodo-<d>) on cards_lodo_nosel/<d>_{val,test}.jsonl;
      heldout = out/qwen3-32b-cur/checkpoint-934 on cards_nosel_{val,test}.jsonl.
Output, in the format stack_cur_eval.qwen_probs reads: stack_cur/lodo_nosel/<job>.<val|test>.json.

  CUDA_VISIBLE_DEVICES=5 python3 experiments/gate/score_qwen_scoring_cards.py --base B --jobs bird,enron,heldout
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json, time, argparse
ap = argparse.ArgumentParser()
ap.add_argument("--base", required=True); ap.add_argument("--jobs", required=True)
ap.add_argument("--adapters", default=os.path.join(os.environ.get("RELIC_GPU_WORKDIR", "."), "out")); ap.add_argument("--limit", type=int, default=0)
a = ap.parse_args()
HERE = os.path.dirname(os.path.abspath(__file__)); S = _loc(_OLD_HERE, "stack_cur"); OUT = os.path.join(S, "lodo_nosel")
os.makedirs(OUT, exist_ok=True)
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
for job in [x for x in a.jobs.split(",") if x]:
    adapter = os.path.join(a.adapters, "qwen3-32b-cur", "checkpoint-934") if job == "heldout" else os.path.join(a.adapters, f"qwen3-32b-lodo-{job}")
    todo = []
    for sp in ("val", "test"):
        path = os.path.join(OUT, f"{job}.{sp}.json" + (".smoke" if a.limit else ""))
        if os.path.exists(path): print(f"{job} {sp}: done already", flush=True); continue
        cards = os.path.join(S, f"cards_nosel_{sp}.jsonl") if job == "heldout" else os.path.join(S, "cards_lodo_nosel", f"{job}_{sp}.jsonl")
        todo.append((sp, path, [json.loads(l) for l in open(cards)][: a.limit or None]))
    if not todo: continue
    model = PeftModel.from_pretrained(base, adapter); model.eval()
    for sp, path, cards in todo:
        rows, t0 = [], time.time()
        with torch.no_grad():
            for n, c in enumerate(cards, 1):
                ids = tok.apply_chat_template([{"role": "user", "content": c["prompt"]}], tokenize=True,
                                              add_generation_prompt=True, enable_thinking=False) + prefix
                lg = model(input_ids=torch.tensor([ids], device="cuda:0"), logits_to_keep=1, use_cache=False).logits[0, -1].float()
                rows.append(dict(idx=c["idx"], dataset=c["dataset"], index_state=c["index_state"], qid=c["qid"], label=c["label"],
                                 prob=float(torch.sigmoid(lg[tid] - lg[fid]))))
                if n % 200 == 0: print(f"  {job} {sp} {n}/{len(cards)}  {(time.time() - t0) / n:.2f} s/card", flush=True)
        json.dump(dict(job=job, split=sp, adapter=adapter, n=len(rows), seconds=time.time() - t0, rows=rows), open(path, "w"))
        print(f"{job} {sp}: {len(rows)} cards in {time.time() - t0:.0f}s", flush=True)
    base = model.unload(); del model; torch.cuda.empty_cache()
print("NOSEL SCORING DONE", flush=True)
