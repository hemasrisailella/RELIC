
from __future__ import annotations
import json, os
from .plan_digest import render as _render, diff_text as _diff

SYSTEM_PROMPT = 'You are an expert Microsoft SQL Server query optimizer. You are given a regex query (regexp_like), a candidate rewrite to LIKE, a compact digest of the ESTIMATED query plan of BOTH (operator tree, access path, where each predicate is evaluated, estimated selectivity and cost) with a line comparing the two, and statistics about the target column. Decide whether executing the LIKE rewrite will be FASTER than the original regex query (i.e. the rewrite is BENEFICIAL). Consider access paths (SQL Server has no trigram index; a prefix LIKE can drive a B-tree seek, and although an anchored regexp_like is documented as SARGable, on this build it is not: an anchored and an unanchored pattern compile to the same table scan. An NVARCHAR(max) column admits no index at all), the optimizer\'s blindness to regexp_like (it assigns a flat 9% selectivity whatever the pattern), whether the rewrite unlocks a parallel plan, OR-of-LIKE explosion for many alternations, selectivity, and column size. Respond with ONLY compact JSON: {"beneficial": true} or {"beneficial": false}.'
RW_SHOW = 2000          # characters of rewrite text shown on a card
_KINDS = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "column_kinds.json")))


def num(x):
    try:
        v = float(x)
        return "?" if v != v else (f"{v:.4g}" if abs(v) < 1e4 else f"{v:.1f}")
    except Exception:
        return "?"


def kind_of(ds, tbl, col):
    """The column's kind (prose, title, name, ...) from column_kinds.json, looked up by dataset or database name."""
    for k in (f"{ds}.{tbl}.{col}", f"{tbl}.{col}", col):
        if k in _KINDS:
            return _KINDS[k] if isinstance(_KINDS[k], str) else _KINDS[k].get("kind", "?")
    for k, v in _KINDS.items():
        if isinstance(v, dict) and v.get("db") == ds and k.split(".", 1)[-1] == f"{tbl}.{col}":
            return v.get("kind", "?")
    return "?"


def render(c: dict) -> str:
    """The full prompt for one query. `c` holds: dataset, table, column, pattern, rewrite (the full rewritten query),
    like_terms, alternation_count, status, regime ("windex" or "woindex"), the column profile (reltuples, avg_len,
    alphabet, char_entropy, n_distinct), mean_trigram_freq, orig_index_used / rw_index_used (bool), and the two plan
    digests (orig_digest, rw_digest)."""
    full = c["rewrite"]; cut = len(full) > RW_SHOW
    shown = full[:RW_SHOW] + (f" ...[{len(full) - RW_SHOW:,} more chars]" if cut else "")
    idx = ("an index EXISTS on the column (B-tree; SQL Server has no trigram index, and an "
           "NVARCHAR(max) column admits none)" if c["regime"] == "windex" else "NO index on the column")
    ind = lambda t: "\n".join("  " + x for x in t.splitlines()); yes = lambda v: "Yes" if v else "No"
    p = c["profile"]
    lines = [
        f"Original query: select * from {c['table']} where regexp_like({c['column']},'{c['pattern']}')",
        f"LIKE rewrite (query as executed): {shown}",
        f"Rewrite SCALE: like_terms={int(c['like_terms'])} (counted in the executed query), alternation_count={int(c['alternation_count'])}, "
        f"rewrite_text_length={len(full)} chars (a large term count => OR-of-LIKE explosion, which usually REGRESSES)."
        + (f" The query text above is cut at {RW_SHOW} chars; the counts are for the full query." if cut else ""),
        f"Translatability: {c['status']};  Index regime: {idx}.",
        f"Column stats: kind={kind_of(c['dataset'], c['table'], c['column'])}, rows={num(p['reltuples'])}, "
        f"avg_len={num(p['avg_len'])}, alphabet={num(p['alphabet'])}, entropy={num(p['char_entropy'])}, "
        f"n_distinct={num(p['n_distinct'])}.",
        f"Pattern mean-trigram-freq={num(c['mean_trigram_freq'])}.",
        f"ORIGINAL plan (regexp_like), estimated: index_used={yes(c['orig_index_used'])}", ind(_render(c['orig_digest'])),
        f"REWRITE plan (LIKE), estimated: index_used={yes(c['rw_index_used'])}", ind(_render(c['rw_digest'])),
        _diff(c['orig_digest'], c['rw_digest'])]
    return SYSTEM_PROMPT + "\n\n" + "\n".join(lines)
