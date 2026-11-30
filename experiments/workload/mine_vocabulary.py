#!/usr/bin/env python3
"""
mine_vocab.py -- per-column vocabulary + selectivity mining (harness step 1).

For each target column: sample rows (TABLESAMPLE on big tables), tokenize
(words for text kinds, k-mers for sequences), count document-frequency (# rows
containing the token), compute selectivity = df / sample_n, and bin it. The
instantiator later draws literals from a chosen selectivity bin -> the knob that
moves an instance between the positive (selective) and negative (common) side.

Output per column: harness/vocab/<id>.csv  (token, df, selectivity, bin)
             plus: harness/vocab/_meta.csv  (one row per column)

Usage: python3 experiments/workload/mine_vocabulary.py [col_id ...]   (no args = all target columns)
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
import subprocess, csv, os, re, sys
from collections import Counter, defaultdict
from target_columns import TARGET_COLUMNS, KIND_TOKENIZER, PG

SAMPLE_N = 200000
HERE = os.path.dirname(os.path.abspath(__file__))
VOCAB_DIR = _loc(_OLD_HERE, "vocab")
os.makedirs(VOCAB_DIR, exist_ok=True)
MAX_TOKENS_OUT = 50000


def _psql(db, args, capture=True):
    env = dict(os.environ, PGPASSWORD=PG["password"])
    cmd = ["psql", "-U", PG["user"], "-h", PG["host"], "-d", db,
           "-v", "ON_ERROR_STOP=1"] + args
    return subprocess.run(cmd, env=env, capture_output=capture, text=True)


def est_rows(db, table):
    r = _psql(db, ["-t", "-A", "-c",
                   f"SELECT reltuples::bigint FROM pg_class WHERE relname='{table}'"])
    try:
        return int((r.stdout or "0").strip())
    except ValueError:
        return 0


def fetch_sample(db, table, col, est):
    tmp = os.path.join(VOCAB_DIR, "_sample.csv")
    if est > SAMPLE_N * 1.5:
        pct = min(100.0, max(0.01, 100.0 * SAMPLE_N / est))
        q = (f'SELECT "{col}" FROM "{table}" TABLESAMPLE SYSTEM ({pct:.4f}) '
             f'WHERE "{col}" IS NOT NULL')
    else:
        q = f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL LIMIT {SAMPLE_N}'
    r = _psql(db, ["-c", f"\\copy ({q}) TO '{tmp}' WITH (FORMAT csv)"])
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    vals = []
    with open(tmp, newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.reader(f):
            if row:
                vals.append(row[0])
    os.remove(tmp)
    return vals


def tok_word(v):
    return set(re.findall(r"[A-Za-z0-9]+", v.lower()))


def tok_kmer(v, ks=(3, 4)):
    s = v.upper()
    out = set()
    for k in ks:
        for i in range(len(s) - k + 1):
            out.add(s[i:i + k])
    return out


def bin_of(sel, df):
    if df == 1:
        return "unique"
    if sel < 1e-4:
        return "ultra_rare"
    if sel < 1e-3:
        return "rare"
    if sel < 1e-2:
        return "low"
    if sel < 1e-1:
        return "medium"
    if sel < 0.5:
        return "common"
    return "very_common"


def mine(cid, dataset, db, table, col, kind):
    est = est_rows(db, table)
    vals = fetch_sample(db, table, col, est)
    n = len(vals)
    if n == 0:
        print(f"  [{cid}] no rows"); return None
    tok = tok_word if KIND_TOKENIZER[kind] == "word" else tok_kmer
    df = Counter()
    alphabet = set()
    total_len = 0
    for v in vals:
        total_len += len(v)
        alphabet |= set(v)
        for t in tok(v):
            if KIND_TOKENIZER[kind] == "word" and len(t) < 2:
                continue
            df[t] += 1
    rows = []
    binc = Counter()
    for t, d in df.most_common(MAX_TOKENS_OUT):
        sel = d / n
        b = bin_of(sel, d)
        binc[b] += 1
        rows.append((t, d, round(sel, 8), b))
    out = os.path.join(VOCAB_DIR, f"{cid}.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["token", "df", "selectivity", "bin"])
        w.writerows(rows)
    meta = dict(id=cid, dataset=dataset, kind=kind, sample_n=n, est_rows=est,
                n_tokens=len(df), alphabet_size=len(alphabet),
                avg_len=round(total_len / n, 1),
                bins="; ".join(f"{k}={binc[k]}" for k in
                     ("unique", "ultra_rare", "rare", "low", "medium", "common", "very_common") if binc[k]))
    print(f"  [{cid}] n={n} tokens={len(df)} alpha={len(alphabet)} avg_len={meta['avg_len']} | {meta['bins']}")
    return meta


def main():
    want = set(sys.argv[1:])
    cols = [c for c in TARGET_COLUMNS if not want or c[0] in want]
    metas = []
    for cid, dataset, db, table, col, kind in cols:
        try:
            m = mine(cid, dataset, db, table, col, kind)
            if m:
                metas.append(m)
        except Exception as e:
            print(f"  [{cid}] ERROR: {e}")
    if metas:
        mp = os.path.join(VOCAB_DIR, "_meta.csv")
        write_header = not os.path.exists(mp) or not want
        with open(mp, "a" if (want and os.path.exists(mp)) else "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(metas[0].keys()))
            if write_header:
                w.writeheader()
            w.writerows(metas)
    print(f"done: {len(metas)} columns -> {VOCAB_DIR}")


if __name__ == "__main__":
    main()
