#!/usr/bin/env python3
"""Qwen's scoring cards without the sampled selectivity, to test whether the gate needs that feature
(it costs most of Stage 3's feature time: experiments/overhead/time_sampled_selectivity.py). Each card keeps
every line but one, whose selectivity value is dropped and whose trigram frequency is kept:

  Sampled regex selectivity on column: 0; pattern mean-trigram-freq=0.0002.
  ->  Pattern mean-trigram-freq=0.0002.

The existing adapters score these cards unchanged (nosel_cur.sh on the GPU box); no model is retrained.
  stack_cur/cards_lodo/<d>_{val,test}.jsonl  -> stack_cur/cards_lodo_nosel/<d>_{val,test}.jsonl
  stack_cur/cards_{val,test}.jsonl           -> stack_cur/cards_nosel_{val,test}.jsonl
  python3 experiments/gate/derive_scoring_cards.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, re, json
HERE = os.path.dirname(os.path.abspath(__file__)); S = _loc(_OLD_HERE, "stack_cur")
PAT = re.compile(r"Sampled regex selectivity on column: [^;\n]*; pattern mean-trigram-freq=")
DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]


def convert(src, dst):
    out = []
    for line in open(src, encoding="utf-8"):
        c = json.loads(line)
        new, n = PAT.subn("Pattern mean-trigram-freq=", c["prompt"])
        assert n == 1, (src, c["qid"], n)
        assert "selectivity on column" not in new and len(c["prompt"]) - len(new) < 60
        c["prompt"] = new; out.append(c)
    with open(dst, "w", encoding="utf-8") as f:
        for c in out: f.write(json.dumps(c, ensure_ascii=False) + "\n")
    return len(out)


os.makedirs(os.path.join(S, "cards_lodo_nosel"), exist_ok=True)
tot = 0
for d in DATASETS:
    for sp in ("val", "test"):
        tot += convert(os.path.join(S, "cards_lodo", f"{d}_{sp}.jsonl"), os.path.join(S, "cards_lodo_nosel", f"{d}_{sp}.jsonl"))
for sp in ("val", "test"):
    tot += convert(os.path.join(S, f"cards_{sp}.jsonl"), os.path.join(S, f"cards_nosel_{sp}.jsonl"))
print(f"{tot} cards written")
