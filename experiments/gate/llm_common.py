"""
llm_common.py -- shared helpers for the OpenAI prompting + finetuning evals:
build a compact, faithful "card" per query (regex, LIKE rewrite, BOTH EXPLAIN
plans, column stats, index regime) and load the shared train/test split.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_INST = "harness/instantiated_v2"  # where INST pointed in the working tree
_OLD_PLAN = "harness/plans_v2"  # where PLAN pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_RES = "harness/results_v2"  # where RES pointed in the working tree
import os, re, sys, csv, json, configparser
import numpy as np
import pandas as pd
from sklearn.metrics import (accuracy_score, precision_score, recall_score, f1_score,
                             matthews_corrcoef, roc_auc_score, confusion_matrix)

LATEST_MODEL = "gpt-5.5"   # newest clean general release on this account


def labels_at(df, threshold=1.05):
    """Re-derive the binary benefit label from stored cold_speedup at any threshold."""
    return (df["cold_speedup"].astype(float) > float(threshold)).astype(int).values


def get_client_and_model(model=None):
    """OpenAI client (key from the OPENAI_API_KEY env var) + model to use."""
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("set OPENAI_API_KEY to run the LLM modeling code "
                           "(export OPENAI_API_KEY=...)")
    from openai import OpenAI
    return OpenAI(api_key=key), (model or LATEST_MODEL)


def chat_predict(client, model, messages, max_tokens=2048):
    """One benefit prediction via Chat Completions, robust to reasoning-model params
    (no temperature; max_completion_tokens; JSON output). Returns 0/1 or None."""
    r = client.chat.completions.create(
        model=model, messages=messages,
        response_format={"type": "json_object"}, max_completion_tokens=max_tokens)
    j = json.loads(r.choices[0].message.content)
    return 1 if j.get("beneficial") in (True, "true", "True", 1) else 0


def metrics(yt, yp, yprob):
    """Shared metric set (identical to train_gbt) for fair model comparison."""
    yt = np.asarray(yt); yp = np.asarray(yp)
    tn, fp, fn, tp = confusion_matrix(yt, yp, labels=[0, 1]).ravel()
    return dict(
        n=int(len(yt)), pos_rate=round(float(np.mean(yt)), 4),
        acc=round(accuracy_score(yt, yp), 4),
        precision_benefit=round(precision_score(yt, yp, zero_division=0), 4),
        recall_benefit=round(recall_score(yt, yp, zero_division=0), 4),
        f1_benefit=round(f1_score(yt, yp, zero_division=0), 4),
        f1_macro=round(f1_score(yt, yp, average="macro", zero_division=0), 4),
        recall_reject=round(tn / (tn + fp) if (tn + fp) else 0, 4),
        mcc=round(matthews_corrcoef(yt, yp), 4) if len(set(yt.tolist())) > 1 else 0.0,
        auc=round(roc_auc_score(yt, yprob), 4) if len(set(yt.tolist())) > 1 else float("nan"))

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
RES = _layout.virtual(_OLD_RES)
PLAN = _layout.virtual(_OLD_PLAN)
INST = _layout.virtual(_OLD_INST)
csv.field_size_limit(2**31 - 1)
DATASETS = ["prosite", "bird", "webpages", "dsb", "tpcds",
            "enron", "dblp", "us_acc", "imdb", "tpch"]

# Engine-specific. PostgreSQL can serve a LIKE from a trigram GIN index; SQL Server has no
# such index. Microsoft documents regexp_like as SARGable when the pattern begins with '^',
# but on SQL Server 2025 RC1 that is not delivered: '^quickly', '^quick[a-z]+' and the
# unanchored 'quickly' all compile to the same table scan with the same 9% estimate and the
# same cost, while LIKE 'quickly%' seeks (see experiments/optimizer_probes/11_regex_sargability.py).
# The prompt states the measured behaviour, not the documented capability.
_SYS_COMMON = (
    "You are given a regex query (regexp_like), a candidate rewrite to LIKE, the query "
    "plans of BOTH, and statistics about the target column. Decide whether executing the "
    "LIKE rewrite will be FASTER than the original regex query (i.e. the rewrite is "
    "BENEFICIAL). Consider access paths, OR-of-LIKE explosion for many alternations, "
    "selectivity, and column size. "
    "Respond with ONLY compact JSON: {\"beneficial\": true} or {\"beneficial\": false}."
)
_SYS = {
    "postgres": "You are an expert PostgreSQL query optimizer. " + _SYS_COMMON.replace(
        "Consider access paths,",
        "Consider access paths (a trigram GIN index can serve LIKE but not regexp_like),"),
    "sqlserver": "You are an expert Microsoft SQL Server query optimizer. " + _SYS_COMMON.replace(
        "the query plans of BOTH,",
        "a compact digest of the ESTIMATED query plan of BOTH (operator tree, access path, "
        "where each predicate is evaluated, estimated selectivity and cost) with a line "
        "comparing the two,").replace(
        "Consider access paths,",
        "Consider access paths (SQL Server has no trigram index; a prefix LIKE can drive a "
        "B-tree seek, and although an anchored regexp_like is documented as SARGable, on "
        "this build it is not: an anchored and an unanchored pattern compile to the same "
        "table scan. An NVARCHAR(max) column admits no index at all), the optimizer's "
        "blindness to regexp_like (it assigns a flat 9% selectivity whatever the pattern), "
        "whether the rewrite unlocks a parallel plan,"),
}
_eng_sys = os.environ.get("RELIC_ENGINE", "postgres").lower()
SYSTEM_PROMPT = _SYS["sqlserver" if _eng_sys.startswith("sql") or _eng_sys == "mssql"
                     else "postgres"]


_DIGEST = None
RW_SHOW = 2000          # chars of rewrite text shown on a SQL Server card


def plan_digest():
    """(dataset|index_state|qid) -> digest entry, built by plan_digest_mss.py."""
    global _DIGEST
    if _DIGEST is None:
        _DIGEST = json.load(open(_loc(_OLD_HERE, "plan_digest_mss.json")))
    return _DIGEST


def _trunc(s, n=600):
    s = s or ""
    return s if len(s) <= n else s[:n] + " ...[truncated]"


def load_raw_lookup():
    """(dataset, index_state, qid) -> dict with regex, rewrite, both plan texts, stats."""
    if PREFIX:
        m = json.load(open(_loc(_OLD_HERE, f"raw_{PREFIX}.json")))
        return {tuple(k.split("|", 2)): v for k, v in m.items()}
    # inst_regex per (dataset,qid)
    inst = {}
    for ds in DATASETS:
        p = _loc(_OLD_INST, f"{ds}.csv")
        if not os.path.exists(p):
            continue
        for r in csv.DictReader(open(p, encoding="utf-8")):
            inst[(ds, r["qid"])] = r.get("inst_regex", "")
    # plans per (dataset,state,qid)
    plans = {}
    for state, suf in [("woindex", ""), ("windex", "_windex")]:
        for ds in DATASETS:
            p = _loc(_OLD_PLAN, f"{ds}{suf}.jsonl")
            if not os.path.exists(p):
                continue
            for line in open(p, encoding="utf-8"):
                try:
                    j = json.loads(line)
                except Exception:
                    continue
                plans[(ds, state, j["qid"])] = (j.get("orig_plan", ""), j.get("rw_plan", ""))
    # result rows for rewrite text + plan-feature summary
    look = {}
    for state, suf in [("woindex", ""), ("windex", "_windex")]:
        for ds in DATASETS:
            p = _loc(_OLD_RES, f"{ds}{suf}.csv")
            if not os.path.exists(p):
                continue
            for r in csv.DictReader(open(p, encoding="utf-8")):
                qid = r["qid"]
                op, rp = plans.get((ds, state, qid), ("", ""))
                look[(ds, state, qid)] = dict(
                    regex=inst.get((ds, qid), ""), rewrite=r.get("rw_query", ""),
                    orig_plan=op, rw_plan=rp, kind=r.get("kind", ""),
                    index_state=state, translatability=r.get("translatability", ""),
                    orig_index_used=r.get("orig_index_used", ""),
                    rw_index_used=r.get("rw_index_used", ""))
    return look


def build_card(row, raw, dfeat, cap=16000):
    """row: a data.parquet row (Series); raw: raw_lookup entry; dfeat: data_features row.
    Shows the FULL rewrite + plans up to `cap` chars each (covers ~p99 of queries),
    and ALWAYS states the true scale (num_like_branches, char-lengths) so even a
    pathological OR-explosion that must be capped is not misrepresented."""
    # Engine-specific: PostgreSQL offers a trigram GIN index; SQL Server has no such thing,
    # only a B-tree, and an NVARCHAR(max) column cannot carry even that. Saying "trigram
    # GIN" on a SQL Server card would state something false to the model.
    _eng = os.environ.get("RELIC_ENGINE", "postgres").lower()
    if _eng.startswith("sql") or _eng == "mssql":
        idx = ("an index EXISTS on the column (B-tree; SQL Server has no trigram index, and "
               "an NVARCHAR(max) column admits none)" if row["index_state"] == "windex"
               else "NO index on the column")
    else:
        idx = ("a trigram GIN index EXISTS on the column" if row["index_state"] == "windex"
               else "NO trigram index on the column")

    def _i(x):
        try:
            return int(float(x))
        except Exception:
            return x
    nb = _i(row.get("lib_num_like_branches"))
    alt = _i(row.get("lib_alternation_count"))
    rwlen = len(raw.get("rewrite", ""))
    oplen = len(raw.get("orig_plan", ""))
    rplen = len(raw.get("rw_plan", ""))
    rw_line = f"LIKE rewrite predicate: {_trunc(raw['rewrite'].split('where', 1)[-1].strip(), cap)}"
    scale_line = (f"Rewrite SCALE: num_like_branches={nb}, alternation_count={alt}, "
                  f"rewrite_text_length={rwlen} chars (a large branch count => OR-of-LIKE explosion, "
                  f"which usually REGRESSES). Full text shown above unless it exceeds {cap} chars.")
    if _eng.startswith("sql") or _eng == "mssql":
        # The count is taken from the query that was actually executed. The library's
        # num_like_branches is stale for 27.6% of SQL Server queries: it was computed once
        # on each template's example instance (e.g. [ST].[RK] -> 4) and copied to every
        # instantiation ([tcu].[isa] -> 9), and Stage 2 rewrites the query afterwards.
        full = raw.get("rewrite", "") or ""
        n_like = len(re.findall(r"\bLIKE\b", full, flags=re.I))
        # Show the start of long OR-of-LIKE lists only; the counts describe the full query.
        # The longest 1% of cards were 24k chars of LIKE terms, which forced multi-GPU
        # sharding, while the plan digests already state the term count.
        cut = len(full) > RW_SHOW
        shown = full[:RW_SHOW] + (f" ...[{len(full) - RW_SHOW:,} more chars]" if cut else "")
        rw_line = f"LIKE rewrite (query as executed): {shown}"
        scale_line = (f"Rewrite SCALE: like_terms={n_like} (counted in the executed query), "
                      f"alternation_count={alt}, rewrite_text_length={rwlen} chars (a large "
                      f"term count => OR-of-LIKE explosion, which usually REGRESSES)."
                      + (f" The query text above is cut at {RW_SHOW} chars; the counts are "
                         f"for the full query." if cut else ""))
    lines = [
        # v3 passes the whole SELECT; v2 passed only the pattern, so keep both shapes.
        (f"Original query: {_trunc(raw['orig_query'], 4000)}" if raw.get("orig_query")
         else f"Regex query predicate: regexp_like({row['kind']}_column, '{_trunc(raw['regex'], 4000)}')"),
        rw_line,
        scale_line,
        f"Translatability: {raw['translatability']};  Index regime: {idx}.",
        f"Column stats: kind={row['kind']}, rows={dfeat.get('col_reltuples','?')}, "
        f"avg_len={_num(dfeat.get('col_avg_len'))}, alphabet={dfeat.get('col_alphabet','?')}, "
        f"entropy={_num(dfeat.get('col_char_entropy'))}, "
        f"n_distinct={_num(dfeat.get('col_n_distinct'))}.",
        f"Sampled regex selectivity on column: {_num(dfeat.get('sample_regex_sel'))}; "
        f"pattern mean-trigram-freq={_num(dfeat.get('mean_trigram_freq'))}.",
    ]
    if _eng.startswith("sql") or _eng == "mssql":
        # SQL Server: the stored plans are ACTUAL plans (STATISTICS XML) and carry measured
        # CPU and elapsed time, so raw XML would hand the model the label. Use the digest
        # of compile-time fields instead, and never fall back to the raw XML.
        key = f"{row['dataset']}|{row['index_state']}|{row['qid']}"
        dg = plan_digest().get(key)
        if dg is None:
            raise KeyError(f"no plan digest for {key}; run plan_digest_mss.py "
                           "(raw SQL Server plans leak runtimes and are not shown)")
        ind = lambda t: "\n".join("  " + x for x in t.splitlines())
        lines += [
            f"ORIGINAL plan (regexp_like), estimated: index_used={raw['orig_index_used']}",
            ind(dg["orig_text"]),
            f"REWRITE plan (LIKE), estimated: index_used={raw['rw_index_used']}",
            ind(dg["rw_text"]),
            dg["diff_text"],
        ]
    else:
        lines += [
            f"ORIGINAL plan (regexp_like), full length {oplen} chars: index_used={raw['orig_index_used']}",
            f"  {_trunc(raw['orig_plan'], cap)}",
            f"REWRITE plan (LIKE), full length {rplen} chars: index_used={raw['rw_index_used']}",
            f"  {_trunc(raw['rw_plan'], cap)}",
        ]
    return "\n".join(lines)


def _num(x):
    try:
        return round(float(x), 4)
    except Exception:
        return x


# Set REGEX_V3=1 to run the whole LLM pipeline on the v3 corpus (pattern-grouped split,
# Stage-2 queries and plans in the cards). Unset, everything behaves exactly as for v2, so
# the published v2 numbers stay reproducible from the same scripts.
V3 = os.environ.get("REGEX_V3", "").strip().lower() not in ("", "0", "no", "false")
# RELIC_PREFIX selects which prepared matrix to read: "v3" is the PostgreSQL campaign,
# "mss" the SQL Server one. It supersedes REGEX_V3 when set, so the two engines' artefacts
# can coexist in this directory without either overwriting the other.
PREFIX = os.environ.get("RELIC_PREFIX", "").strip() or ("v3" if V3 else "")


def data_path():
    return _loc(_OLD_HERE, f"data_{PREFIX}.parquet" if PREFIX else "data.parquet")


def load_split():
    return json.load(open(_loc(_OLD_HERE, f"split_{PREFIX}.json" if PREFIX else "split.json")))
