#!/usr/bin/env python3
"""Unpack the large data (Git LFS archives in data/large/) into place: the executed query plans of the final campaign
(data/campaign/plans), the language model's training and scoring cards (data/gate/stack/cards_*), and the column
samples the gate's trigram features were computed from (data/gate/column_samples). Run once after
`git lfs pull`; the analyses that read plans or cards need them.
  python3 experiments/setup/unpack_large_data.py
"""
import os, tarfile
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for a in sorted(os.listdir(os.path.join(ROOT, "data", "large"))):
    if a.endswith(".tar.gz"):
        with tarfile.open(os.path.join(ROOT, "data", "large", a)) as tf:
            names = [m.name for m in tf.getmembers()]
            assert all(n.startswith("data/") and ".." not in n for n in names), a
            tf.extractall(ROOT)
        print(f"{a}: {len(names)} entries unpacked")
