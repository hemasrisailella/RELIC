#!/usr/bin/env python3
"""
instantiate.py -- harness step 2.

For each dataset, take the 1000 library patterns and produce 1000 runnable
queries by (a) ROUTING each pattern to the best-fit target column in that
dataset (by kind), and (b) INSTANTIATING the pattern's literals/char-classes
from that column's mined vocabulary at an assigned selectivity bin (the pos/neg
lever). Structure + translatability class are preserved.

  1000 patterns x 11 datasets = ~11k queries, tagged by table/column/bin.

Output: harness/instantiated/<dataset>.csv
Usage:  python3 experiments/workload/instantiate_workload.py [dataset ...]   (no args = all)
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
import os, re, csv, sys, random
from collections import defaultdict, Counter
from target_columns import TARGET_COLUMNS, KIND_TOKENIZER

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

HERE = os.path.dirname(os.path.abspath(__file__))
VOCAB_DIR = _loc(_OLD_HERE, "vocab")
OUT_DIR = _loc(_OLD_HERE, "instantiated")
os.makedirs(OUT_DIR, exist_ok=True)
LIB = _loc(_OLD_HERE, "pattern_library.csv")

BIN_ORDER = ["unique", "ultra_rare", "rare", "low", "medium", "common", "very_common"]
BIN_CYCLE = ["very_common", "common", "medium", "low", "rare", "ultra_rare"]  # regress -> benefit
GENERIC_KINDS = {"prose", "title", "name", "vocab"}


# ---------- load per-column vocabulary ----------
def load_vocab():
    vocab = {}       # col_id -> {bin: [tokens]}
    chars = {}       # col_id -> [chars by freq]
    for f in os.listdir(VOCAB_DIR):
        if not f.endswith(".csv") or f.startswith("_"):
            continue
        cid = f[:-4]
        by_bin = defaultdict(list)
        cf = Counter()
        for r in csv.DictReader(open(os.path.join(VOCAB_DIR, f), encoding="utf-8")):
            t = r["token"]
            by_bin[r["bin"]].append(t)
            for ch in set(t):
                cf[ch] += int(r["df"])
        vocab[cid] = by_bin
        chars[cid] = [c for c, _ in cf.most_common() if c.isalnum()]
    return vocab, chars


def tokens_at(vocab_col, target_bin, rng, k=1):
    """k distinct tokens near target_bin (nearest non-empty bin fallback)."""
    order = sorted(BIN_ORDER, key=lambda b: abs(BIN_ORDER.index(b) - BIN_ORDER.index(target_bin)))
    pool = []
    for b in order:
        pool = vocab_col.get(b, [])
        if len(pool) >= k:
            break
    if not pool:
        for b in BIN_ORDER:
            if vocab_col.get(b):
                pool = vocab_col[b]; break
    if not pool:
        return ["x"] * k
    if len(pool) >= k:
        return rng.sample(pool, k)          # distinct
    return [rng.choice(pool) for _ in range(k)]


# ---------- pattern -> preferred column kind ----------
def affinity(regex):
    if "@" in regex:
        return "email"
    if len(re.findall(r"(?:\\d|\[0-9\])\s*\{?\d", regex)) >= 2 and re.search(r"[-.() ]", regex):
        return "phone"
    if len(re.findall(r"\[[A-Z]{2,}\]", regex)) >= 2:
        return "sequence"
    return "generic"


def choose_column(cols, aff, rr):
    if aff == "sequence":
        cands = [c for c in cols if c[5] in ("protein", "dna")]
    elif aff in ("phone", "email"):
        cands = [c for c in cols if c[5] == aff]
    else:
        cands = []
    if not cands:
        cands = [c for c in cols if c[5] in GENERIC_KINDS] or cols
    i = rr[aff] % len(cands); rr[aff] += 1
    return cands[i]


# ---------- instantiation ----------
# A template slot starts with a LETTER ({tok},{cc},{c1}); regex quantifiers
# ({3},{2,4},{16,}) start with a digit/comma and must NOT be treated as slots.
SLOT = re.compile(r"\{[A-Za-z][^}]*\}")


def fill_template(tmpl, vocab_col, colchars, target_bin, rng):
    """Substitute {slots}: inside [..] -> alphabet chars; else -> vocab tokens."""
    out, depth, i = [], 0, 0
    n_tok = len(SLOT.findall(tmpl)) or 1
    toks = tokens_at(vocab_col, target_bin, rng, max(1, n_tok))
    ti = 0
    while i < len(tmpl):
        c = tmpl[i]
        if c == "[":
            depth += 1; out.append(c); i += 1; continue
        if c == "]":
            depth = max(0, depth - 1); out.append(c); i += 1; continue
        m = SLOT.match(tmpl, i)
        if m:
            if depth > 0:                       # char-class slot
                w = 2 + (len(m.group()) % 3)
                pool = colchars[:15] or list("abcdefghijklmnop")
                out.append("".join(rng.sample(pool, min(w, len(pool)))))
            else:                                # token slot
                out.append(re.escape(toks[ti % len(toks)]) if False else toks[ti % len(toks)])
                ti += 1
            i = m.end(); continue
        out.append(c); i += 1
    return "".join(out)


LITRUN = re.compile(r"[A-Za-z]{3,}")


def fill_concrete(regex, vocab_col, target_bin, rng):
    """Replace literal word-runs (outside [..] and not escaped) with vocab tokens."""
    # mask char-class interiors and escapes so we don't edit inside them
    spans, depth, i = [], 0, 0
    masked = list(regex)
    while i < len(regex):
        c = regex[i]
        if c == "\\":
            masked[i] = "\x00"
            if i + 1 < len(regex):
                masked[i + 1] = "\x00"
            i += 2; continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth = max(0, depth - 1)
        if depth > 0:
            masked[i] = "\x00"
        i += 1
    masked = "".join(masked)
    subs = []
    for m in LITRUN.finditer(masked):
        subs.append((m.start(), m.end()))
    if not subs:
        return regex, False
    toks = tokens_at(vocab_col, target_bin, rng, len(subs))
    res, last = [], 0
    for k, (s, e) in enumerate(subs):
        res.append(regex[last:s]); res.append(toks[k % len(toks)]); last = e
    res.append(regex[last:])
    return "".join(res), True


# A concrete character class carries the characters of the corpus the pattern was MINED
# from, not of the column it is being instantiated against. A PROSITE signature's
# '[LIVMS]' lands unchanged on lowercase prose and matches nothing: measured on the v3
# campaign, patterns with an uppercase class returned zero rows on 85% of queries (88-97%
# on the nine non-protein datasets) against 47% for the rest. Instantiation already draws
# LITERALS from the column's own vocabulary; this does the same for class members.
CLASS_RE = re.compile(r"(?<!\\)\[(\^?)((?:\\.|[^\]\\])*)\]")
CLASS_KEEP = 0.5          # keep a class whose members are already this common in the column


def _class_chars(body):
    """Members of a class body, expanding small ranges; None if it cannot be read."""
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            ch = body[i + 1]; i += 2
        else:
            ch = body[i]; i += 1
        if i < len(body) and body[i] == "-" and i + 1 < len(body):
            hi = body[i + 1]; i += 2
            if ord(hi) < ord(ch) or ord(hi) - ord(ch) > 64:
                return None
            out += [chr(c) for c in range(ord(ch), ord(hi) + 1)]
        else:
            out.append(ch)
    return out or None


def remap_classes(regex, colchars, rng):
    """Rewrite character classes whose members do not occur in the target column.

    The class keeps its size and its polarity; only the members change, drawn from the
    column's own alphabet in frequency order. A class already made of characters the
    column contains -- a PROSITE class on PROSITE, '[0-9]' anywhere -- is left alone, so
    this is idempotent and a no-op on the datasets the pattern suits."""
    pool = [c for c in colchars if c.isalnum()]
    if not pool:
        return regex, 0
    present = set(pool)
    changed = 0

    def sub(m):
        nonlocal changed
        neg, body = m.group(1), m.group(2)
        members = _class_chars(body)
        if not members:
            return m.group(0)
        overlap = sum(1 for c in members if c in present) / len(members)
        if overlap >= CLASS_KEEP:
            return m.group(0)
        k = min(len(set(members)), len(pool))
        picked = rng.sample(pool[: max(12, k)], k)
        changed += 1
        return "[" + neg + "".join(sorted(set(picked))) + "]"

    return CLASS_RE.sub(sub, regex), changed


def instantiate(row, vocab_col, colchars, target_bin, rng):
    tmpl = row["template"]
    regex = row["regex"]
    if SLOT.search(tmpl):
        inst = fill_template(tmpl, vocab_col, colchars, target_bin, rng)
        mode = "template"
    else:
        inst, changed = fill_concrete(regex, vocab_col, target_bin, rng)
        mode = "literal-swap" if changed else "verbatim"
    inst = inst.replace("{{", "{").replace("}}", "}")   # heal template artifacts
    inst, nremap = remap_classes(inst, colchars, rng)
    if nremap and mode == "verbatim":
        mode = "class-remap"
    return inst, mode


# ---------- main ----------
def main():
    want = set(sys.argv[1:])
    vocab, chars = load_vocab()
    patterns = list(csv.DictReader(open(LIB, encoding="utf-8")))
    ds_cols = defaultdict(list)
    for c in TARGET_COLUMNS:
        ds_cols[c[1]].append(c)
    datasets = [d for d in ds_cols if not want or d in want]

    fields = ["qid", "dataset", "db", "table", "column", "kind", "pattern_id",
              "family", "source", "translatability", "target_bin", "inst_mode",
              "orig_regex", "inst_regex"]
    for ds in datasets:
        # qid is the stable join key into results_v3 and everything derived from it, but it
        # was minted from the library's ROW ORDER, which has since changed. Reuse the qid an
        # earlier run gave each pattern_id so regenerating does not renumber the workload.
        # ... and the same for the ROUTING (which column) and the SELECTIVITY BIN, which
        # are likewise functions of the row index. Re-deriving them would silently rebuild
        # the workload's selectivity design; reusing them keeps this change to the one
        # thing it is about, the characters inside a class.
        prior, used = {}, set()
        prev = os.path.join(OUT_DIR, f"{ds}.csv")
        if os.path.exists(prev):
            for r in csv.DictReader(open(prev, encoding="utf-8")):
                prior[r["pattern_id"]] = r; used.add(r["qid"])
        cols = ds_cols[ds]
        rr = Counter()
        rows = []
        for idx, p in enumerate(patterns):
            aff = affinity(p["regex"])
            col = choose_column(cols, aff, rr)      # (id,dataset,db,table,column,kind)
            cid = col[0]
            tbin = BIN_CYCLE[idx % len(BIN_CYCLE)]
            pr = prior.get(p["pattern_id"])
            if pr is not None:                      # BEFORE instantiating: the routing and
                col = next((cc for cc in cols       # the bin are inputs, not just metadata
                            if cc[3] == pr["table"] and cc[4] == pr["column"]), col)
                cid = col[0]
                tbin = pr["target_bin"] or tbin
            rng = random.Random(f"{ds}|{p['pattern_id']}")
            inst, mode = instantiate(p, vocab.get(cid, {}), chars.get(cid, []), tbin, rng)
            qid = pr["qid"] if pr is not None else None
            if qid is None:
                k = idx + 1
                while f"{ds}_{k:04d}" in used:
                    k += 1
                qid = f"{ds}_{k:04d}"; used.add(qid)
            rows.append(dict(qid=qid, dataset=ds, db=col[2],
                             table=col[3], column=col[4], kind=col[5],
                             pattern_id=p["pattern_id"], family=p["family"],
                             source=p["source"], translatability=p["translatability"],
                             target_bin=tbin, inst_mode=mode,
                             orig_regex=p["regex"], inst_regex=inst))
        with open(os.path.join(OUT_DIR, f"{ds}.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(rows)
        bycol = Counter(r["column"] for r in rows)
        bymode = Counter(r["inst_mode"] for r in rows)
        print(f"{ds:10s} {len(rows)} queries | cols {dict(bycol)} | modes {dict(bymode)}")
    print(f"done -> {OUT_DIR}")


if __name__ == "__main__":
    main()
