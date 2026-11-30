#!/usr/bin/env python3
"""Make all 1,000 library patterns runnable on SQL Server, not just translatable.

Three patterns were translatable by Stage 1 but rejected by SQL Server's REGEXP_LIKE
itself, so the campaign had no baseline to time against and declined them in all ten
datasets (1000 -> 997 rows per dataset). SQL Server's regex is RE2, which has no
lookahead, no backreferences and no \\uXXXX escapes.

  hf_0052   [\\u0021-\\u002f...]            -> the SAME class written with literal characters.
                                            RE2 accepts it, sre_parse reads it identically,
                                            and the expansion is unchanged at 3,219 branches.
                                            This is a re-encoding, not a replacement.
  tax_0017  {t}|foxes(?=.*sleep)           -> {t}|zzz[a-z]{3,7}
  tax_0019  {t}|(\\w+)\\1x                  -> {t}|qqq[0-9]{2,6}

The two taxonomy patterns are genuinely replaced: lookahead and backreferences have no RE2
equivalent. Both substitutes keep the family's shape (an alternation whose literal branch
becomes a LIKE sieve while the other branch needs the regex), stay `partial` under both
dialects and both newline settings, and are decided SOUND by verify/.

  python3 experiments/workload/fix_re2_incompatible.py            # dry run
  python3 experiments/workload/fix_re2_incompatible.py --apply
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_RELIC_ROOT = "RELIC"  # where RELIC_ROOT pointed in the working tree
import os, re, csv, sys, shutil, argparse
HERE = os.path.dirname(os.path.abspath(__file__))
RELIC_ROOT = os.path.dirname(HERE)
PROJ = os.path.dirname(RELIC_ROOT)
pass
csv.field_size_limit(sys.maxsize)
from build_pattern_library import analyze
import relic.translate as rt
from relic.classify import classify
from tsql_compat import unsupported_reason

LIB = _loc(_OLD_PROJ, "pattern_library", "pattern_library_v2.csv")
U_ESC = re.compile(r"\\u([0-9a-fA-F]{4})")


def decode_u(s):
    """'\\u0021' -> '!': the same character class, in a syntax RE2 also accepts."""
    return U_ESC.sub(lambda m: chr(int(m.group(1), 16)), s)


def rewrite_row(r):
    """Return (new_regex, new_template, note) for a pattern RE2 cannot compile."""
    pid = r["pattern_id"]
    if pid == "hf_0052":
        return (decode_u(r["regex"]), decode_u(r["template"]),
                "punctuation class; \\uXXXX escapes re-encoded as literal characters for RE2")
    if pid == "tax_0017":
        return ("{t}|zzz[a-z]{3,7}".replace("{t}", _slot(r)), "{t}|zzz[a-z]{3,7}",
                "one branch is a LIKE sieve, one branch stays regex "
                "(replaced a lookahead branch, which RE2 cannot compile)")
    if pid == "tax_0019":
        return ("{t}|qqq[0-9]{2,6}".replace("{t}", _slot(r)), "{t}|qqq[0-9]{2,6}",
                "one branch is a LIKE sieve, one branch stays regex "
                "(replaced a backreference branch, which RE2 cannot compile)")
    raise KeyError(pid)


def _slot(r):
    """The literal the stored example instance put in the template's {t} slot."""
    head, _, _ = r["template"].partition("{t}")
    rest = r["regex"][len(head):]
    tail = r["template"].split("{t}", 1)[1]
    return rest[: len(rest) - len(tail)] if tail and rest.endswith(tail) else rest.split("|")[0]


def derived(rgx, col_names):
    """analyze() plus the informational rewrite columns, under SQL Server semantics."""
    out = {k: v for k, v in analyze(rgx).items() if k in col_names}
    t1, t2 = rt._ENGINE.set("sqlserver"), rt._COL_NEWLINE.set(True)
    try:
        sql, status, _form = classify(rgx, "COL")
    finally:
        rt._ENGINE.reset(t1); rt._COL_NEWLINE.reset(t2)
    out["translatability"] = status
    if "like_rewrite" in col_names:
        out["like_rewrite"] = sql
    if "num_like_branches" in col_names:
        out["num_like_branches"] = len(re.findall(r"\bLIKE\b", sql, re.I))
    if "has_residual_regex" in col_names:
        out["has_residual_regex"] = int("regexp_like" in sql.lower())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    rows = list(csv.DictReader(open(LIB, encoding="utf-8")))
    cols = list(rows[0])
    targets = ("hf_0052", "tax_0017", "tax_0019")
    for r in rows:
        if r["pattern_id"] not in targets:
            continue
        before = dict(r)
        rgx, tmpl, note = rewrite_row(r)
        r["regex"], r["template"], r["note"] = rgx, tmpl, note
        r.update(derived(rgx, cols))
        print(f"--- {r['pattern_id']}")
        print(f"    regex  {before['regex'][:70]!r}\n        -> {rgx[:70]!r}")
        print(f"    transl {before['translatability']} -> {r['translatability']}, "
              f"branches {before['num_like_branches']} -> {r['num_like_branches']}, "
              f"RE2 decline: {unsupported_reason(before['regex'])} -> {unsupported_reason(rgx)}")

    bad = [(r["pattern_id"], unsupported_reason(r["regex"]), r["translatability"]) for r in rows
           if unsupported_reason(r["regex"]) or r["translatability"] not in ("complete", "partial")]
    print(f"\n{len(rows)} patterns; still unrunnable or untranslatable: {len(bad)} {bad[:5]}")
    if a.apply:
        shutil.copy(LIB, LIB + ".pre_re2fix")
        with open(LIB, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader(); w.writerows(rows)
        print(f"wrote {LIB} (backup {LIB}.pre_re2fix)")
    else:
        print("dry run; pass --apply to write")


if __name__ == "__main__":
    main()
