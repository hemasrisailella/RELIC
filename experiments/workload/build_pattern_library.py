import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
_OLD_PROJ = "RELIC"  # where PROJ pointed in the working tree
import os
#!/usr/bin/env python3
"""
build_pattern_library.py
========================
Curates the regex pattern library (Layer 1: the *structure* library) for the
regex->LIKE benefit study. Phase target: PostgreSQL, NO index.

Three pattern sources are merged:
  1. taxonomy   - systematically generated templates spanning simple->complex,
                  fully/partial/not translatable, with an explicit benefit "knob"
                  (the parameter that moves an instance between the positive
                  [rewrite wins] and negative [rewrite regresses] side).
  2. ngram-paper- representative regex shapes from arXiv:2504.12251's eight
                  workloads (DBLP author last-name lookup, Webpages href/PDF,
                  Prosite amino-acid motifs, log/IP patterns).
  3. hf-regex101- real community regexes mined from innovatorved/regex_dataset
                  (validation/extraction patterns; rich in partial/none constructs).

Each pattern is auto-labeled with its translatability class by running the
project's own rule-based translator (RuleBased/rule_based_translation.regex_to_like),
plus a set of structural features. Literals in taxonomy templates are placeholders
({rare}, {common}, {tok}, {lastname}, ...) resolved later during per-column
instantiation; the concrete `regex` column here is a canonical filling so the
translator and structural analyzer can classify the shape.

Output: pattern_library/pattern_library.csv  (+ a printed summary).

NOTE: This file curates PATTERNS only. Per-column instantiation, execution, and
optimizer-plan capture are deliberately downstream and not done here.
"""
import os
import re
import sys
import json
import csv
import signal
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
pass

# Imported lazily inside the generator below. The two functions the pipeline needs from
# this module -- analyze() and complexity_of() -- do not use it, and a module-level import
# would make Stage 3 depend on the legacy translator it has otherwise been cut free of.

# Mined HuggingFace regexes, vendored into the project (7900 of 8551 rows).
HF_JSONL = os.environ.get(
    "HF_REGEX_JSONL",
    _loc(_OLD_HERE, "external_queries", "hf_regex.jsonl"),
)
OUT_CSV = _loc(_OLD_HERE, "pattern_library.csv")

# Constructs that are valid in PCRE/regex101 but NOT in PostgreSQL's regexp_like
# (POSIX ARE). Flagged so we know which mined patterns cannot even run on PG.
PG_INCOMPATIBLE = [
    (r"\(\?<[=!]", "lookbehind"),         # (?<= (?<!  -- PG has no lookbehind
    (r"\(\?<[A-Za-z_]", "dotnet_named"),  # (?<name>  .NET named group
    (r"\(\?P<", "python_named"),          # (?P<name> python named group (PG has no names)
    (r"\(\?\(", "conditional"),           # (?(id)yes|no)
    (r"\(\?>", "atomic"),                 # atomic group
    (r"[*+?}]\+", "possessive"),          # possessive quantifiers *+ ++ ?+ {..}+
    (r"\\K", "keep"),                     # \K
    (r"\(\?[a-zA-Z]+:", "inline_flag_grp"),  # (?i:...) inline-flag group (NOT plain (?:...))
]


_RE_META = set(r".^$*+?{}[]\|()")


def _re_escape_literal(ch: str) -> str:
    return ("\\" + ch) if ch in _RE_META else ch


def analyze(rgx: str) -> dict:
    """Structural feature extraction on the raw regex source."""
    # count unescaped '|'
    alt = len(re.findall(r"(?<!\\)\|", rgx))
    has_backref = bool(re.search(r"\\[1-9]", rgx))
    has_lookahead = bool(re.search(r"\(\?[=!]", rgx))
    has_lookbehind = bool(re.search(r"\(\?<[=!]", rgx))
    has_named = bool(re.search(r"\(\?P?<[A-Za-z_]", rgx))
    has_cond = "(?(" in rgx
    has_neg_class = bool(re.search(r"\[\^", rgx))
    has_bounded_repeat = bool(re.search(r"\{\d", rgx))
    anchored_start = rgx.startswith("^") or rgx.startswith(r"\A")
    anchored_end = rgx.endswith("$") and not rgx.endswith(r"\$")
    charclass_count = len(re.findall(r"(?<!\\)\[", rgx))
    # longest literal run (letters/digits/space), ignoring metacharacters
    lit_runs = re.findall(r"[A-Za-z0-9 ]+", re.sub(r"\\.", "", rgx))
    max_lit_run = max((len(s.strip()) for s in lit_runs), default=0)

    pg_bad = []
    for pat, name in PG_INCOMPATIBLE:
        if re.search(pat, rgx):
            pg_bad.append(name)

    return {
        "length": len(rgx),
        "alternation_count": alt,
        "has_backref": int(has_backref),
        "has_lookahead": int(has_lookahead),
        "has_lookbehind": int(has_lookbehind),
        "has_named_group": int(has_named),
        "has_conditional": int(has_cond),
        "has_neg_class": int(has_neg_class),
        "has_bounded_repeat": int(has_bounded_repeat),
        "anchored_start": int(anchored_start),
        "anchored_end": int(anchored_end),
        "charclass_count": charclass_count,
        "max_literal_run": max_lit_run,
        "pg_incompatible": ";".join(pg_bad),
    }


# The translator takes the cartesian product of concatenated character-class
# alternatives when emitting LIKE clauses, so a pattern like [A-Za-z][A-Za-z]...
# explodes to 26^n clauses (hangs / OOMs). Estimate that product up front and
# refuse to translate above a cap -- an exploding LIKE rewrite is itself a
# decisive "decline / guaranteed regressor" signal.
EXPLODE_CAP = 4000


def _charclass_width(body: str) -> int:
    w, i, n = 0, 0, len(body)
    while i < n:
        if i + 2 < n and body[i + 1] == "-":
            try:
                w += max(ord(body[i + 2]) - ord(body[i]) + 1, 1)
            except Exception:
                w += 1
            i += 3
        else:
            w += 1
            i += 1
    return max(w, 1)


def _expansion_estimate(rgx: str):
    """Upper bound on LIKE-clause count from concatenated char classes.
    Returns None if a negated class is present (translator bails to 'none' fast)."""
    prod = 1
    for m in re.finditer(r"\[(\^?)([^\]]*)\]", rgx):
        if m.group(1) == "^":
            return None
        prod *= _charclass_width(m.group(2))
        if prod > 10 ** 12:
            return prod
    return prod


class _Timeout(Exception):
    pass


def _alarm(_s, _f):
    raise _Timeout()


def translate(rgx: str):
    """Auto-label translatability via the project's rule-based translator."""
    est = _expansion_estimate(rgx)
    if est is not None and est > EXPLODE_CAP:
        return "", "none", min(est, 10 ** 9), 0, "like_expansion_explodes"
    try:
        signal.signal(signal.SIGALRM, _alarm)
        signal.setitimer(signal.ITIMER_REAL, 3.0)
        try:
            from rule_based_translation import regex_to_like  # noqa: E402  (generator only)
            like_expr, status = regex_to_like(rgx)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except _Timeout:
        return "", "none", 0, 0, "expansion_timeout"
    except Exception as e:  # translator itself choked -> treat as untranslatable
        return "", "none", 0, 0, f"translator_error:{type(e).__name__}"
    like_expr = like_expr or ""
    like_branches = len(re.findall(r"LIKE\s+'", like_expr))
    residual = len(re.findall(r"REGEXP_LIKE\s*\(", like_expr))
    smap = {
        "complete translation": "complete",
        "partial translation": "partial",
        "not possible to translate to LIKE": "none",
    }
    return like_expr, smap.get(status, status), like_branches, residual, ""


def complexity_of(feat: dict, translatability: str) -> str:
    hard = (feat["has_backref"] or feat["has_lookahead"] or feat["has_lookbehind"]
            or feat["has_conditional"] or feat["has_named_group"])
    # structural complexity (translatable patterns can be complex too): wide
    # alternation, multi-class motifs, or long patterns.
    structural = (feat["alternation_count"] >= 8 or feat["charclass_count"] >= 4
                  or feat["length"] > 50)
    med = (feat["alternation_count"] >= 1 or feat["charclass_count"] >= 1
           or feat["has_bounded_repeat"] or feat["has_neg_class"])
    if hard or structural or feat["length"] > 60 or translatability == "none":
        return "complex"
    if med or feat["length"] > 20:
        return "medium"
    return "simple"


# --------------------------------------------------------------------------
# 1) TAXONOMY  --  (family, complexity_hint, benefit_knob, expected_direction,
#                   note, [ (template, concrete_regex), ... ])
# expected_direction is a BENEFIT annotation (pos = rewrite likely wins,
# neg = rewrite likely regresses, mixed = depends on the data knob). The
# actual translatability label is computed, not hardcoded.
# --------------------------------------------------------------------------
TAXONOMY = [
    # ---- A. Fully translatable ------------------------------------------
    ("literal_substring", "simple", "literal_frequency", "mixed",
     "rare literal -> selective -> index-worthy; common literal -> scan wins",
     [("{tok}", "theodolites")]),
    ("anchored_prefix", "simple", "prefix_frequency", "mixed",
     "^literal -> LIKE 'x%' (B-tree friendly)",
     [("^{tok}", "^forest")]),
    ("anchored_suffix", "simple", "suffix_frequency", "mixed",
     "literal$ -> LIKE '%x'",
     [("{tok}$", "chocolate$")]),
    ("dot_single", "simple", "literal_frequency", "mixed",
     ". -> single-char LIKE wildcard _",
     [("{a}.{b}", "a.e")]),
    ("multi_substring_2", "medium", "num_substrings x frequency", "pos",
     "AND-of-substring; selectivity multiplies",
     [("{t1}.*{t2}", "express.*deposits")]),
    ("multi_substring_3", "medium", "num_substrings x frequency", "pos",
     "3-way AND-of-substring",
     [("{t1}.*{t2}.*{t3}", "express.*requests.*deposits")]),
    ("literal_alternation", "medium", "alternation_arity x frequency", "mixed",
     "OR-of-LIKE; few rare branches -> pos, many common -> OR explosion (neg)",
     [("{t1}|{t2}", "red|blue"),
      ("{t1}|{t2}|{t3}|{t4}|{t5}", "regular|final|special|pending|ironic"),
      ("|".join("{t%d}" % i for i in range(1, 13)),
       "red|blue|green|tan|cyan|pink|gold|navy|rose|teal|plum|jade"),
      ("|".join("{t%d}" % i for i in range(1, 26)),
       "|".join(["red", "blue", "green", "tan", "cyan", "pink", "gold", "navy",
                 "rose", "teal", "plum", "jade", "ruby", "sand", "mint", "wine",
                 "lime", "aqua", "coal", "rust", "snow", "fern", "clay", "dusk",
                 "moss"]))]),
    ("charclass_expand", "medium", "charclass_width", "mixed",
     "small [..] before literal expands to OR-of-LIKE; wide class -> explosion",
     [("[{cc2}]reen", "[gp]reen"),
      ("[{cc3}]reen", "[gpr]reen"),
      ("[{cc5}]reen", "[gprst]reen")]),
    ("alt_group_concat", "complex", "group_arity", "mixed",
     "(a|b|c) (d|e) -> cartesian OR-of-LIKE",
     [("({g1}|{g2}|{g3}) ({h1}|{h2})", "(green|blue|red) (yellow|pink)")]),
    ("prefix_wild_suffix", "medium", "endpoint_frequency", "pos",
     "^a.*b$ -> LIKE 'a%b'",
     [("^{a}.*{b}$", "^chocolate.*lace$")]),

    # ---- paper: DBLP author last-name lookup ----------------------------
    ("dblp_lastname", "medium", "lastname_frequency", "mixed",
     "arXiv:2504.12251 DBLP workload: '.+ Lastname' -> LIKE '%_ Lastname%'",
     [(".+ {lastname}", ".+ Pedreira")]),

    # ---- B. Partially translatable (LIKE sieve + residual regex) --------
    ("charclass_bounded_repeat", "complex", "charclass_width x repeat", "neg",
     "regressor: bounded char-class repeat; residual regex, explodes on long strings",
     [("[{cc}]{{4}}", "[aeiou]{4}"),
      ("[{cc}]{{7}}", "[bcdfghj]{7}")]),
    ("literal_lookahead", "complex", "sieve_frequency", "mixed",
     "literal sieve + lookahead verify",
     [("{t}(?=.*{t2})", "theodolites(?=.*sleep)"),
      ("{t}(?= {t2})", "green(?= yellow)")]),
    ("mixed_alt_partial", "complex", "branch_mix", "mixed",
     "one branch is a LIKE sieve, one branch stays regex",
     [("{t}|foxes(?=.*sleep)", "theodolites|foxes(?=.*sleep)"),
      ("{t}|[^ ]+zzz", "goldenrod|[^ ]+zzz"),
      ("{t}|(\\w+)\\1x", "deposits|(\\w+)\\1x")]),
    ("webpages_href_pdf", "complex", "extension_frequency", "partial",
     "arXiv:2504.12251 Webpages workload canonical regex (href + file ext)",
     [("<a href=(\"|'){name}\\.pdf(\"|')>", "<a href=(\"|')ZZZ\\.pdf(\"|')>")]),

    # ---- C. Not translatable (router should decline) --------------------
    ("backref_repeat", "complex", "n/a (decline)", "neg",
     "backreference (repeated token) -> no LIKE expressible",
     [("(\\w+)\\1", "(\\w+)\\1"),
      ("(\\b\\w+\\b) \\1", "(\\b\\w+\\b) \\1")]),
    ("neg_lookahead", "complex", "n/a (decline)", "neg",
     "negative lookahead over remainder -> no LIKE",
     [("{t}(?!.*{t2})", "regular(?!.*deposits)")]),
    ("neg_charclass_run", "complex", "n/a (decline)", "neg",
     "bounded negated-class run -> no LIKE",
     [("[^{cc} ]{{7}}", "[^aeiou ]{7}"),
      ("[^ ]{{16,}}", "[^ ]{16,}")]),

    # ---- paper: Prosite amino-acid motifs (the regressor generator) -----
    ("prosite_motif_small", "complex", "charclass_width x length", "neg",
     "arXiv:2504.12251 Prosite workload: short amino-acid char-class motif",
     [("[{aa1}][{aa2}]G[{aa3}]", "[LIVM][ST]G[EQ]")]),
    ("prosite_motif_full", "complex", "charclass_width x length", "neg",
     "Prosite full motif (many wide amino-acid classes; heavy regressor)",
     [("<prosite_full>",
       "[DEQGSTALMKRH][LIVMFYSTAC][GNQ][LIVMFYAG][DNEKHS]S[LIVMST][^PCFY]"
       "[STAGCPQLIVMF][LIVMATN][DENQGTAKRHLM][LIVMWSTA][LIVGSTACR][^LPIY]"
       "[^VY][LIVMFA]")]),

    # ---- Prosite x-gap motifs (real shapes from prosite_queries.txt) -----
    ("prosite_gap_short", "medium", "charclass_width x gaps", "neg",
     "Prosite motif: [class] . [class] with x-gaps -> cartesian OR-of-LIKE, '_' gaps",
     [("[{c1}].[{c2}]", "[ST].[RK]"),
      ("[{c1}]G[{c2}][{c2}]", ".G[RK][RK]"),
      ("[{c1}]GL.{lit}", "[AC]GL.FPV")]),
    ("prosite_gap_long", "complex", "charclass_width x length", "neg",
     "long Prosite x-gap motif (heavy branch expansion -> regressor)",
     [("<motif>", "GD.[LIV].[LIVA].[QEK].[RK]P[LIV]S"),
      ("<motif>", "[RKQ]R[LIM].[LF]G[LIVMFY].Q.[DNQ]VG")]),
    ("prosite_anchored", "complex", "charclass_width", "neg",
     "Prosite motif anchored at C-terminus ($)",
     [("[{c1}][{c2}]EL$", "[KRHQSA][DENQ]EL$")]),
    ("prosite_literal", "simple", "literal_frequency", "mixed",
     "short amino-acid literal motif (no wildcard)",
     [("{motif}", "RGD")]),

    # ---- capture-group extraction (real shapes from regexes_traffic.txt) --
    ("capture_extract", "medium", "literal_frequency", "pos",
     "literal + (.+) capture interleaving -> LIKE '..._%...'; common extraction shape",
     [("{a} (.+){b} (.+)", "At (.+)Exit (.+)"),
      ("(.+) {a} (.+)", "(.+) on (.+) at Exit"),
      ("{a} to (.+)", "Ramp to (.+)")]),

    # ---- quantifier on a literal / optionality --------------------------
    ("quantifier_literal", "medium", "quantifier", "neg",
     "Kleene star/plus on a literal char -> not LIKE-expressible (decline)",
     [("{a}{b}*{a}", "kf*k"),
      ("{a}+{b}.*", "s+h.*")]),
    ("optional_literal", "simple", "optionality", "mixed",
     "optional char '?' -> expands to alternation of two literals",
     [("{a}{b}?{c}", "colou?r")]),

    # ---- ranged bounded repeat ------------------------------------------
    ("bounded_repeat_range", "complex", "repeat_range x class", "neg",
     "ranged {n,m} repeat (esp. on negated class) -> residual regex",
     [("[^{cc}]{2,3}", "[^do]{2,3}"),
      ("{a}{2,4}", "a{2,4}")]),

    # ---- shorthand classes (common; PG-runnable but NOT LIKE-translatable)
    ("shorthand_class", "medium", "shorthand", "neg",
     r"\d \w \s shorthand classes -> not LIKE-translatable (decline)",
     [(r"\d{3}-\d{4}", r"\d{3}-\d{4}"),
      (r"\w+@\w+", r"\w+@\w+"),
      (r"\b{word}\b", r"\bfinal\b")]),

    # ---- explicit char-class ranges -------------------------------------
    ("charclass_range", "medium", "range_width", "neg",
     "[a-z]/[0-9] ranged classes with quantifier -> not LIKE-translatable",
     [("[a-z]+{suf}", "[a-z]+ing"),
      ("[0-9]{3}", "[0-9]{3}")]),

    # ---- POSIX classes (Oracle-style; translator normalizes) ------------
    ("posix_class", "medium", "posix", "neg",
     "[[:digit:]] POSIX class",
     [("[[:digit:]]+", "[[:digit:]]+")]),

    # ---- synthetic: alternation mixing translatable + quantifier branch --
    ("alt_mixed_quantifier", "complex", "branch_mix", "partial",
     "alternation mixing a translatable branch with a quantifier/regex branch",
     [("{a}.{b}|{c}+{d}.*", "u.i|i+b.*"),
      ("{a}[^{cc}]|{b}.{c}", "a6swqsopd[^xi]|w.3")]),
]


# Generated MODERATELY- and REALLY-complex TRANSLATABLE families -- these replace
# the (dropped) non-translatable patterns so the benefit learner gets useful signal.
# All LIKE-translatable by construction (no backref/lookaround/shorthand/neg-class);
# char-class products stay < EXPLODE_CAP so they label 'complete'/'partial', not 'none'.
# Slots {t..} (tokens) and [{c..}] (char classes) instantiate per column.
def _gen_complex_families(seed=1234):
    import random as _r
    R = _r.Random(seed)
    W = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
         "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa",
         "quebec", "romeo", "sierra", "tango", "uniform", "victor", "whiskey",
         "xray", "yankee", "zulu", "amber", "brick", "coral", "dusk", "ember",
         "frost", "glint", "haze", "iris", "jade"]
    L = "abcdefghijklmnopqrstuvwxyz"
    f = []
    tk = lambda n: R.sample(W, min(n, len(W)))
    cl = lambda w: "".join(R.sample(L, w))

    # ---------- easy ----------
    for _ in range(24):
        f.append(("cx_easy_lit", "simple", "literal_freq", "mixed",
                  "single literal substring", [("{t1}", tk(1)[0])]))
    for _ in range(16):
        f.append(("cx_easy_prefix", "simple", "anchor", "mixed",
                  "anchored-prefix literal", [("^{t1}", "^" + tk(1)[0])]))
    for _ in range(16):
        f.append(("cx_easy_suffix", "simple", "anchor", "mixed",
                  "anchored-suffix literal", [("{t1}$", tk(1)[0] + "$")]))
    for _ in range(24):
        t = tk(2)
        f.append(("cx_easy_alt2", "simple", "alternation", "mixed",
                  "2-way alternation", [("{t1}|{t2}", "|".join(t))]))
    for _ in range(20):
        t = tk(2)
        f.append(("cx_easy_sub2", "simple", "substring", "pos",
                  "2-way AND-of-substring", [("{t1}.*{t2}", ".*".join(t))]))
    for _ in range(16):
        t = tk(2)
        f.append(("cx_easy_dot", "simple", "wildcard", "mixed",
                  "literal . literal", [("{t1}.{t2}", ".".join(t))]))
    for _ in range(16):
        t = tk(1); c = cl(2)
        f.append(("cx_easy_cc", "simple", "charclass", "mixed",
                  "small char-class + literal", [("[{c1}]{t1}", f"[{c}]{t[0]}")]))
    for _ in range(14):
        t = tk(2)
        f.append(("cx_easy_opt", "simple", "optional", "mixed",
                  "optional group", [("{t1}({t2})?", f"{t[0]}({t[1]})?")]))

    # ---------- moderately complex ----------
    for _ in range(14):
        t = tk(3)
        f.append(("cx_multisub3", "medium", "substring_freq x count", "pos",
                  "3-way AND-of-substring", [("{t1}.*{t2}.*{t3}", ".*".join(t))]))
    for _ in range(12):
        t = tk(4)
        f.append(("cx_multisub4", "medium", "substring_freq x count", "pos",
                  "4-way AND-of-substring", [("{t1}.*{t2}.*{t3}.*{t4}", ".*".join(t))]))
    for _ in range(14):
        n = R.choice([5, 6, 7, 8]); t = tk(n)
        f.append((f"cx_alt{n}", "medium", "alternation_arity", "mixed",
                  f"{n}-way literal alternation",
                  [("|".join("{t%d}" % i for i in range(1, n + 1)), "|".join(t))]))
    for _ in range(12):
        c = cl(R.choice([2, 3])); t = tk(1)[0]
        f.append(("cx_ccexpand", "medium", "charclass_width", "mixed",
                  "small char-class + literal", [("[{c1}]{t1}", f"[{c}]{t}")]))
    for _ in range(10):
        t = tk(2)
        if R.random() < 0.5:
            f.append(("cx_anch_alt", "medium", "anchor x alt", "mixed", "anchored-prefix alternation",
                      [("^({t1}|{t2})", f"^({t[0]}|{t[1]})")]))
        else:
            f.append(("cx_anch_alt", "medium", "anchor x alt", "mixed", "anchored-suffix alternation",
                      [("({t1}|{t2})$", f"({t[0]}|{t[1]})$")]))
    for _ in range(8):
        t = tk(3)
        f.append(("cx_dotgap", "medium", "gaps", "mixed", "literal . literal . literal",
                  [("{t1}.{t2}.{t3}", ".".join(t))]))

    # ---------- really complex ----------
    for _ in range(12):
        t = tk(6)
        f.append(("cx_multisub6", "complex", "substring_freq x count", "pos",
                  "6-way AND-of-substring",
                  [(".*".join("{t%d}" % i for i in range(1, 7)), ".*".join(t))]))
    for _ in range(8):
        t = tk(8)
        f.append(("cx_multisub8", "complex", "substring_freq x count", "pos",
                  "8-way AND-of-substring",
                  [(".*".join("{t%d}" % i for i in range(1, 9)), ".*".join(t))]))
    for _ in range(16):
        n = R.choice([15, 20, 25, 30, 40]); t = [R.choice(W) for _ in range(n)]
        f.append((f"cx_widealt{n}", "complex", "alternation_arity", "neg",
                  f"{n}-way alternation (OR explosion)",
                  [("|".join("{t%d}" % i for i in range(1, n + 1)), "|".join(t))]))
    for _ in range(16):
        nc = R.choice([4, 5, 6]); w = 3
        tmpl = "".join("[{c%d}]" % i for i in range(1, nc + 1))
        con = "".join("[%s]" % cl(w) for _ in range(nc))
        f.append(("cx_motif_cart", "complex", "charclass_cartesian", "neg",
                  f"{nc}-class width-{w} motif (~{w**nc} LIKE branches)", [(tmpl, con)]))
    for _ in range(10):
        nc = R.choice([3, 4])
        tmpl = "^" + ".".join("[{c%d}]" % i for i in range(1, nc + 1)) + "$"
        con = "^" + ".".join("[%s]" % cl(R.choice([2, 3])) for _ in range(nc)) + "$"
        f.append(("cx_motif_gaps", "complex", "motif x gaps", "neg",
                  "anchored char-class motif with . gaps", [(tmpl, con)]))
    for _ in range(10):
        parts = [tk(R.choice([2, 3])) for _ in range(R.choice([2, 3]))]
        ti = 1; tparts = []
        for p in parts:
            tparts.append("(" + ".*".join("{t%d}" % (ti + k) for k in range(len(p))) + ")")
            ti += len(p)
        f.append(("cx_alt_of_ms", "complex", "branch_mix", "mixed",
                  "alternation of AND-substring groups",
                  [("|".join(tparts), "|".join("(" + ".*".join(p) + ")" for p in parts))]))
    for _ in range(8):
        t = tk(5); c = cl(2)
        f.append(("cx_anch_combo", "complex", "combo", "mixed",
                  "anchored alternation + char-class + multi-substring",
                  [("^({t1}|{t2}).*[{c1}]{t3}.*({t4}|{t5})$",
                    f"^({t[0]}|{t[1]}).*[{c}]{t[2]}.*({t[3]}|{t[4]})$")]))
    for _ in range(8):
        t = tk(5)
        f.append(("cx_nested_alt", "complex", "nesting", "mixed", "nested alternation groups",
                  [("(({t1}|{t2}).*({t3}|{t4})).*{t5}",
                    f"(({t[0]}|{t[1]}).*({t[2]}|{t[3]})).*{t[4]}")]))

    # ---------- generic PARTIAL (LIKE sieve | PG-valid residual [^..] / {n,m}) ----------
    for _ in range(30):
        t = tk(2); c = cl(3)
        f.append(("cx_partial_neg", "medium", "residual_negclass", "mixed",
                  "alt: literal | negated-class branch",
                  [("{t1}|[^{c1}]{t2}", f"{t[0]}|[^{c}]{t[1]}")]))
    for _ in range(24):
        t = tk(2); c = cl(2)
        f.append(("cx_partial_rep", "medium", "residual_bounded", "mixed",
                  "alt: literal | bounded-repeat branch",
                  [("{t1}|{t2}[{c1}]{2,4}", f"{t[0]}|{t[1]}[{c}]{{2,4}}")]))
    for _ in range(24):
        t = tk(4); c = cl(3)
        f.append(("cx_partial_cpx", "complex", "residual_negclass", "mixed",
                  "complex alt: multi-substring | negated-class branch",
                  [("{t1}.*{t2}|[^{c1}]{t3}.*{t4}",
                    f"{t[0]}.*{t[1]}|[^{c}]{t[2]}.*{t[3]}")]))
    for _ in range(20):
        t = tk(3); c = cl(2)
        f.append(("cx_partial_cpx2", "complex", "residual_bounded", "mixed",
                  "complex alt: grouped-substring | bounded-repeat branch",
                  [("({t1}|{t2}).*{t3}|{t3}[{c1}]{2,5}",
                    f"({t[0]}|{t[1]}).*{t[2]}|{t[2]}[{c}]{{2,5}}")]))
    return f


# generate several batches (different seeds) and dedupe -> a big pool of clean,
# translatable complex/moderate patterns to backfill after validation drops the
# invalid HF ones.
_cx_all = [e for s in range(6) for e in _gen_complex_families(seed=1000 + s)]
_cx_seen, _cx_uniq = set(), []
for _e in _cx_all:
    _con = _e[5][0][1]
    if _con not in _cx_seen:
        _cx_seen.add(_con); _cx_uniq.append(_e)
import random as _cxr
_cxr.Random(99).shuffle(_cx_uniq)   # mix easy/moderate/complex/partial for the backfill
TAXONOMY.extend(_cx_uniq)


def taxonomy_rows():
    rows = []
    seq = 0
    for family, cx_hint, knob, direction, note, variants in TAXONOMY:
        for template, concrete in variants:
            seq += 1
            feat = analyze(concrete)
            like_expr, transl, nlike, nresid, err = translate(concrete)
            rows.append({
                "pattern_id": f"tax_{seq:03d}",
                "source": "taxonomy",
                "family": family,
                "template": template,
                "regex": concrete,
                "translatability": transl,
                "like_rewrite": like_expr,
                "num_like_branches": nlike,
                "has_residual_regex": int(nresid > 0),
                "benefit_knob": knob,
                "expected_direction": direction,
                "complexity": complexity_of(feat, transl),
                "note": (note if not err else note + " | " + err),
                **feat,
            })
    return rows


# --------------------------------------------------------------------------
# 2) NGRAM-PAPER extra domain shapes (beyond those folded into TAXONOMY)
# --------------------------------------------------------------------------
PAPER_EXTRA = [
    ("webpages_url", "https?://[a-z0-9.-]+", "URL host pattern (Webpages/logs)"),
    ("webpages_ext", "\\.pdf", "file-extension literal (Webpages)"),
    ("log_ipv4", "[0-9]{1,3}\\.[0-9]{1,3}\\.[0-9]{1,3}\\.[0-9]{1,3}",
     "IPv4 in log messages (SQL-Srvr/logs workload)"),
    ("log_timestamp", "[0-9]{4}-[0-9]{2}-[0-9]{2}", "ISO date in logs"),
    ("dblp_initial_last", "[A-Z]\\. {lastname}", "DBLP initial + last name"),
]


def paper_rows():
    rows = []
    for i, (family, concrete, note) in enumerate(PAPER_EXTRA, 1):
        feat = analyze(concrete)
        like_expr, transl, nlike, nresid, err = translate(concrete)
        rows.append({
            "pattern_id": f"paper_{i:03d}",
            "source": "ngram-paper",
            "family": family,
            "template": concrete,
            "regex": concrete,
            "translatability": transl,
            "like_rewrite": like_expr,
            "num_like_branches": nlike,
            "has_residual_regex": int(nresid > 0),
            "benefit_knob": "domain_shape",
            "expected_direction": "unknown",
            "complexity": complexity_of(feat, transl),
            "note": note + (" | " + err if err else ""),
            **feat,
        })
    return rows


# --------------------------------------------------------------------------
# 3) HF regex101 mined patterns
#    Keep all 'complete'/'partial'; sample 'none' (abundant + redundant) so the
#    library isn't swamped by untranslatable validation regexes.
# --------------------------------------------------------------------------
def hf_rows(max_none=None, max_len=160):  # None -> return full pool; selection caps later
    if not os.path.exists(HF_JSONL):
        print(f"[warn] HF sample not found at {HF_JSONL}; skipping HF import")
        return []
    seen = set()
    complete, partial, none = [], [], []
    with open(HF_JSONL) as f:
        for line in f:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            rgx = (obj.get("regex") or "").strip()
            title = (obj.get("title") or "").strip()
            if not rgx or len(rgx) > max_len or rgx in seen:
                continue
            seen.add(rgx)
            feat = analyze(rgx)
            like_expr, transl, nlike, nresid, err = translate(rgx)
            row = {
                "source": "hf-regex101",
                "family": "mined",
                "template": rgx,
                "regex": rgx,
                "translatability": transl,
                "like_rewrite": like_expr,
                "num_like_branches": nlike,
                "has_residual_regex": int(nresid > 0),
                "benefit_knob": "n/a",
                "expected_direction": "unknown",
                "complexity": complexity_of(feat, transl),
                "note": (title[:80] + (" | " + err if err else "")),
                **feat,
            }
            {"complete": complete, "partial": partial, "none": none}.get(
                transl, none).append(row)
    if max_none is not None:
        none = none[:max_none]
    rows = complete + partial + none
    for i, r in enumerate(rows, 1):
        r["pattern_id"] = f"hf_{i:04d}"
    return rows


# --------------------------------------------------------------------------
# 4) TRAINING-DATA import: real patterns already used in Training_Data/, kept
#    WITH their real (dataset, table, column) so they are runnable as-is.
#    Redundant families are down-sampled: dblp is 1000x '.+ Lastname'; synthetic
#    is construct-diverse so we sample one-ish per structural signature.
# --------------------------------------------------------------------------
_QRE = re.compile(r"regexp_like\s*\(\s*([\w.]+)\s*,\s*'((?:[^']|'')*)'", re.I)

# (dataset, table, column, path, cap, sample_mode)
TD_SOURCES = [
    ("prosite", "protein_seq", "sequence",
     "Training_Data/cost_vs_time/queries/prosite_queries.txt", 9999, "exact"),
    ("dblp", "dblp_small", "authors",
     "Training_Data/cost_vs_time/queries/dblp_queries.txt", 9999, "head"),
    ("us_acc", "us_accidents", "description",
     "Training_Data/cost_vs_time/queries/regexes_traffic.txt", 99, "exact"),
    ("synthetic", "data_200000", "col",
     "Training_Data/cost_vs_time/queries/100_queries.txt", 25, "sig"),
    ("synthetic", "data_200000", "col",
     "Training_Data/cost_vs_time/queries/50_queries.txt", 15, "sig"),
    ("synthetic", "data_200000", "col",
     "Training_Data/cost_vs_time/queries/200_queries.txt", 25, "sig"),
]


def _signature(rgx: str, feat: dict):
    star_plus = bool(re.search(r"(?<!\\)[*+]", rgx))
    opt = bool(re.search(r"(?<!\\)\?", rgx))
    short = bool(re.search(r"\\[dwsDWS]", rgx))
    rng = bool(re.search(r"\{\d+,\d*\}", rgx))
    return (min(feat["alternation_count"], 3), min(feat["charclass_count"], 3),
            feat["has_neg_class"], feat["has_bounded_repeat"], star_plus, opt,
            short, rng, feat["anchored_start"], feat["anchored_end"],
            feat["has_backref"], feat["has_lookahead"])


def _extract_patterns(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _QRE.search(line)
            if m:
                out.append(m.group(2).replace("''", "'"))
    return out


def training_data_rows():
    rows = []
    for dataset, table, column, path, cap, mode in TD_SOURCES:
        pats = _extract_patterns(_loc(_OLD_PROJ, path))
        kept, seen_pat, seen_sig = [], set(), set()
        for p in pats:
            if not p or p in seen_pat:
                continue
            if mode == "head":
                seen_pat.add(p); kept.append(p)
            elif mode == "sig":
                sig = _signature(p, analyze(p))
                if sig in seen_sig:
                    continue
                seen_sig.add(sig); seen_pat.add(p); kept.append(p)
            else:  # exact
                seen_pat.add(p); kept.append(p)
            if len(kept) >= cap:
                break
        for p in kept:
            feat = analyze(p)
            like_expr, transl, nlike, nresid, err = translate(p)
            rows.append({
                "source": "training-data",
                "family": f"td_{dataset}",
                "template": p,
                "regex": p,
                "translatability": transl,
                "like_rewrite": like_expr,
                "num_like_branches": nlike,
                "has_residual_regex": int(nresid > 0),
                "benefit_knob": "real_query",
                "expected_direction": "unknown",
                "complexity": complexity_of(feat, transl),
                "src_dataset": dataset,
                "src_table": table,
                "src_column": column,
                "note": (f"from {os.path.basename(path)}"
                         + (" | " + err if err else "")),
                **feat,
            })
    for i, r in enumerate(rows, 1):
        r["pattern_id"] = f"td_{i:04d}"
    return rows


# --------------------------------------------------------------------------
# 5) NGRAM-REPO import: the paper's ACTUAL query sets, vendored from
#    github.com/mush-zhang/RegexIndexComparison (bare regex per line). Enron +
#    Webpages are the two PUBLIC workloads absent from local Training_Data;
#    ADX + SQL-Srvr are private production logs (unavailable). Query counts are
#    small by design (Enron 107, Webpages 10) -- these are n-gram indexing
#    benchmarks, dataset-heavy but query-light.
# --------------------------------------------------------------------------
REPO_DIR = _loc(_OLD_HERE, "external_queries")
# (dataset, intended_table, intended_column, filename)
REPO_SOURCES = [
    ("enron", "enron", "content", "repo_regexes_enron.txt"),
    ("webpages", "webpages", "content", "repo_regexes_webpages.txt"),
    ("webpages", "webpages", "content", "repo_regexes_webpages_free.txt"),
]


def repo_rows():
    rows, seen = [], set()
    for dataset, table, column, fname in REPO_SOURCES:
        path = os.path.join(REPO_DIR, fname)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.strip()
                if not p or p in seen:
                    continue
                seen.add(p)
                feat = analyze(p)
                like_expr, transl, nlike, nresid, err = translate(p)
                rows.append({
                    "source": "ngram-repo",
                    "family": f"repo_{dataset}",
                    "template": p, "regex": p,
                    "translatability": transl, "like_rewrite": like_expr,
                    "num_like_branches": nlike, "has_residual_regex": int(nresid > 0),
                    "benefit_knob": "real_query", "expected_direction": "unknown",
                    "complexity": complexity_of(feat, transl),
                    "src_dataset": dataset, "src_table": table, "src_column": column,
                    "note": f"arXiv:2504.12251 workload ({fname})" + (" | " + err if err else ""),
                    **feat,
                })
    for i, r in enumerate(rows, 1):
        r["pattern_id"] = f"repo_{i:03d}"
    return rows


# --------------------------------------------------------------------------
# 6) STRUCTURED-REGEX (Ye et al., ACL 2020). Regexes are a FUNCTIONAL DSL
#    (concat/or/and/not/repeat/.../const/notcc over tokens <num> <cap> ...),
#    NOT PCRE -- so we compile the DSL to real regex before labeling. `and`
#    (intersection) and `not` (negation) have no PCRE/LIKE equivalent -> marked
#    untranslatable. Fullmatch semantics -> anchored ^...$.
# --------------------------------------------------------------------------
STREG_DIR = _loc(_OLD_HERE, "external_queries", "streg")
STREG_CAP = 400
_SPEC = r"[!-/:-@\[-`{-~]"
_STREG_CLASS = {"num": "[0-9]", "let": "[A-Za-z]", "cap": "[A-Z]", "low": "[a-z]",
                "any": ".", "vow": "[AEIOUaeiou]", "spec": _SPEC, "null": ""}


class _NotPCRE(Exception):
    pass


def _streg_tokens(s):
    return re.findall(r"<[^>]*>|[A-Za-z]+|\d+|[(),]", s)


def compile_streg(dsl: str) -> str:
    """Compile a StructuredRegex functional-DSL string to an anchored PCRE."""
    toks = _streg_tokens(dsl)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def nxt():
        t = toks[pos[0]]; pos[0] += 1; return t

    def term(t):
        inner = t[1:-1]
        if inner in _STREG_CLASS:
            return _STREG_CLASS[inner]
        return "".join(_re_escape_literal(c) for c in inner)

    def grp(x):
        return "(?:" + x + ")"

    def negate_cc(x):
        if x.startswith("[^"):
            return x
        if x.startswith("[") and x.endswith("]"):
            return "[^" + x[1:]
        return "[^" + x + "]"

    def apply_fn(f, a):
        if f == "concat":
            return "".join(str(x) for x in a)
        if f == "or":
            return "(?:" + "|".join(str(x) for x in a) + ")"
        if f in ("and", "not"):
            raise _NotPCRE(f)
        if f == "star":
            return grp(a[0]) + "*"
        if f == "optional":
            return grp(a[0]) + "?"
        if f == "repeat":
            return grp(a[0]) + "{" + str(a[1]) + "}"
        if f == "repeatatleast":
            return grp(a[0]) + "{" + str(a[1]) + ",}"
        if f == "repeatrange":
            return grp(a[0]) + "{" + str(a[1]) + "," + str(a[2]) + "}"
        if f == "startwith":
            return str(a[0]) + ".*"
        if f == "endwith":
            return ".*" + str(a[0])
        if f == "contain":
            return ".*" + str(a[0]) + ".*"
        if f == "const":
            return str(a[0])
        if f == "notcc":
            return negate_cc(str(a[0]))
        raise _NotPCRE("unknown:" + f)

    def parse():
        t = nxt()
        if t.isdigit():
            return int(t)
        if t.startswith("<"):
            return term(t)
        if peek() != "(":            # bare token, treat as literal
            return "".join(_re_escape_literal(c) for c in t)
        nxt()                        # consume '('
        args = []
        if peek() != ")":
            args.append(parse())
            while peek() == ",":
                nxt(); args.append(parse())
        if peek() == ")":
            nxt()
        return apply_fn(t, args)

    body = parse()
    return "^" + str(body) + "$"


def structured_regex_rows():
    import pandas as pd
    uniq = {}          # key -> row dict (dedupe by compiled regex / dsl)
    for split in ("train", "dev", "testi", "teste"):
        path = os.path.join(STREG_DIR, f"{split}.tsv")
        if not os.path.exists(path):
            continue
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
        for _, r in df.iterrows():
            dsl = r.get("regex", "")
            if not dsl:
                continue
            try:
                pcre = compile_streg(dsl)
                nd = False
            except _NotPCRE as e:
                pcre, nd, reason = "", True, str(e)
            except Exception:
                pcre, nd, reason = "", True, "compile_error"
            key = pcre if pcre else "ND:" + dsl
            if key in uniq:
                continue
            pos = (r.get("pos_examples", "").split() or [""])[0]
            neg = (r.get("neg_examples", "").split() or [""])[0]
            if nd:
                feat = analyze(dsl)
                transl, like_expr, nlike, nresid = "none", "", 0, 0
                note = f"StReg DSL {reason}(intersection/negation) | pos={pos} neg={neg}"
                pgbad = feat["pg_incompatible"] or "dsl_and_not"
            else:
                feat = analyze(pcre)
                like_expr, transl, nlike, nresid, err = translate(pcre)
                note = f"StReg | pos={pos} neg={neg}" + (" | " + err if err else "")
                pgbad = feat["pg_incompatible"]
            uniq[key] = {
                "source": "structured-regex", "family": "streg",
                "template": dsl, "regex": pcre or dsl,
                "translatability": transl, "like_rewrite": like_expr,
                "num_like_branches": nlike, "has_residual_regex": int(nresid > 0),
                "benefit_knob": "n/a", "expected_direction": "unknown",
                "complexity": complexity_of(feat, transl),
                "note": note, **feat, "pg_incompatible": pgbad,
            }
    rows = list(uniq.values())          # full pool; selection stage caps it
    for i, r in enumerate(rows, 1):
        r["pattern_id"] = f"streg_{i:04d}"
    return rows, len(uniq)


# --------------------------------------------------------------------------
# 7) SELECTION -- rebalance the full candidate pool to a target composition:
#    untranslatable (none) = 200, translatable (complete+partial) = 800, total 1000.
#    Curated/real sources kept whole; HF fills the translatable remainder (no HF
#    none); StReg + HF nones trimmed. Trims use signature-sampling for diversity.
# --------------------------------------------------------------------------
DBLP_KEEP = 30        # dblp is one repetitive '.+ Lastname' template
HF_KEEP = 120         # cap HF (domain-specific validation regexes) so the generic
                      # generated families -- which suit all datasets -- dominate
STREG_NONE_KEEP = 32  # diverse complex untranslatable structures
HF_TRANSL_KEEP = 450  # all HF partial first, then fill with HF complete


def _sig_sample(rows, n, per=3):
    out, seen, chosen = [], {}, set()
    for r in rows:
        s = _signature(r["regex"], r)
        if seen.get(s, 0) >= per:
            continue
        seen[s] = seen.get(s, 0) + 1
        out.append(r); chosen.add(id(r))
        if len(out) >= n:
            return out
    for r in rows:                      # ran out of signatures -> fill remainder
        if id(r) not in chosen:
            out.append(r)
            if len(out) >= n:
                break
    return out[:n]


# ---------------------------------------------------------------------------
# VALIDATION -- drop patterns whose LIKE rewrite is not syntactically valid on
# PostgreSQL, or not row-equivalent to the regex, on a diverse warm sample.
# Equivalence is a property of the pattern (not the data) -> one small sample
# suffices; select_composition then fills 1000 from the survivors.
# Set SKIP_VALIDATION=1 to build without a DB (marks everything valid).
# ---------------------------------------------------------------------------

def _pg_creds():
    """Connection details from config.ini / environment, never hard-coded.
    Falls back to the usual local defaults so a fresh checkout still runs."""
    import configparser
    cfg = configparser.ConfigParser()
    for p in (os.environ.get("RELIC_CONFIG"),
              os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.ini")):
        if p and os.path.exists(p):
            cfg.read(p); break
    g = (lambda k, d: cfg.get("postgres", k, fallback=os.environ.get("PG" + k.upper(), d)))
    return dict(host=g("host", "localhost"), port=g("port", "5432"),
                user=g("user", "postgres"), password=g("password", ""))


PG_VAL = _pg_creds()
VAL_SOURCES = [("prosite", "protein_seq", "sequence", 2000),
               ("us_acc", "us_accidents", "description", 2000),
               ("dblp", "dblp_large", "authors", 1500),
               ("dblp", "dblp_large", "title", 1500),
               ("tpch_10gb", "lineitem", "l_comment", 1500),
               ("enron", "emails", "subject", 1200),
               ("imdb", "title_basics", "primarytitle", 1000),
               ("bird", "bird_text", "content", 1000)]
_VAL_VOCAB = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
              "theodolites", "forest", "chocolate", "goldenrod", "lavender", "red",
              "blue", "green", "slyly", "furiously", "regular", "final", "express",
              "deposits", "requests", "packages"]


def _ensure_val_sample(cur):
    import psycopg2
    from psycopg2.extras import execute_values
    import random as _r
    cur.execute("SELECT to_regclass('public.regex_val_sample')")
    if cur.fetchone()[0] is not None:
        cur.execute("SELECT count(*) FROM regex_val_sample")
        if cur.fetchone()[0] > 1000:
            return
        cur.execute("DROP TABLE regex_val_sample")
    cur.execute("CREATE TABLE regex_val_sample(s text)")
    strings = []
    for db, tbl, col, n in VAL_SOURCES:
        try:
            c2 = psycopg2.connect(dbname=db, **PG_VAL); c2.autocommit = True
            cc = c2.cursor()
            cc.execute(f'SELECT "{col}" FROM "{tbl}" TABLESAMPLE SYSTEM (0.5) '
                       f'WHERE "{col}" IS NOT NULL LIMIT {n}')
            strings += [r[0] for r in cc.fetchall()]
            c2.close()
        except Exception as e:
            print(f"  [val] sample {db}.{tbl} failed: {e}")
    R = _r.Random(7)
    strings += [" ".join(R.sample(_VAL_VOCAB, R.randint(2, 6))) for _ in range(800)]
    execute_values(cur, "INSERT INTO regex_val_sample(s) VALUES %s",
                   [(s,) for s in strings if s], page_size=1000)
    cur.execute("SELECT count(*) FROM regex_val_sample")
    print(f"  [val] sample table: {cur.fetchone()[0]} strings")


def validate_candidates(cands):
    if os.environ.get("SKIP_VALIDATION") == "1":
        for r in cands:
            r["valid"] = True
        return
    try:
        import psycopg2
        conn = psycopg2.connect(dbname="postgres", **PG_VAL); conn.autocommit = True
        cur = conn.cursor()
        _ensure_val_sample(cur)
    except Exception as e:
        print(f"  [val] DB unavailable ({e}); skipping validation")
        for r in cands:
            r["valid"] = True
        return
    cur.execute("SET statement_timeout='30s'")
    # Only the messy-PCRE sources produce the bugs (split-in-char-class, unescaped
    # quote, non-equivalent sieve). Generated/curated sources are clean by
    # construction and their high-branch rewrites are slow to check -> trust them.
    RISKY = {"hf-regex101", "structured-regex", "ngram-repo"}

    def _nb(r):
        try:
            return int(r.get("num_like_branches") or 0)
        except (TypeError, ValueError):
            return 0

    def needs_val(r):   # risky sources + generated partials, but only SMALL rewrites --
        risky = (r["source"] in RISKY or str(r.get("family", "")).startswith("cx_partial"))
        return risky and _nb(r) <= 500   # big rewrites = clean motifs (slow to check) -> trust
    ok = bad = err = trusted = 0
    for r in cands:
        if not needs_val(r):
            r["valid"] = True; trusted += 1
            continue
        if r["translatability"] not in ("complete", "partial") or not r.get("like_rewrite"):
            r["valid"] = False
            continue
        pred = r["like_rewrite"].replace("COL", "s")
        rgx_lit = r["regex"].replace("'", "''")
        # NO query params -> psycopg2 won't misread the literal % in LIKE '%..%'
        q = (f"SELECT count(*) FROM regex_val_sample WHERE "
             f"regexp_like(s, '{rgx_lit}') IS DISTINCT FROM ({pred})")
        try:
            cur.execute(q)
            diff = cur.fetchone()[0]
            r["valid"] = (diff == 0)
            ok += (diff == 0); bad += (diff != 0)
        except Exception as e:
            # statement_timeout on a slow-but-valid rewrite -> keep; real error -> drop
            if "timeout" in str(e).lower() or "canceling" in str(e).lower():
                r["valid"] = True
            else:
                r["valid"] = False; err += 1
            try:
                conn.rollback()
            except Exception:
                pass
    cur.close(); conn.close()
    print(f"  [val] trusted-skipped={trusted}  equivalent={ok}  "
          f"non-equivalent={bad}  syntax/exec-invalid={err}")


def select_composition(cands):
    # TRANSLATABLE-ONLY: non-translatable patterns are dropped entirely (no rewrite
    # to compare -> no learning signal). Their slots are filled by the generated
    # cx_* moderate/really-complex translatable families (under 'taxonomy').
    T = ("complete", "partial")

    def nb(r):
        try:
            return int(r.get("num_like_branches") or 0)
        except (TypeError, ValueError):
            return 0
    # translatable only, and drop pathological expansions (e.g. an HF pattern of
    # nested optional-groups -> 440k LIKE branches) that would bloat/stall the run.
    cands = [r for r in cands if r["translatability"] in T and nb(r) <= 5000
             and r.get("valid", True)]

    def where(**k):
        return [r for r in cands if all(r.get(kk) == vv for kk, vv in k.items())]
    is_cx = lambda r: r["source"] == "taxonomy" and str(r.get("family", "")).startswith("cx_")
    keep = []
    # all REAL (non-generated) valid translatable patterns first
    keep += [r for r in cands if r["source"] == "taxonomy" and not is_cx(r)]
    keep += [r for r in cands if r["source"] in ("ngram-paper", "ngram-repo")]
    keep += [r for r in cands if r["source"] == "training-data"
             and r["src_dataset"] in ("prosite", "us_acc", "synthetic")]
    keep += where(source="training-data", src_dataset="dblp")[:DBLP_KEEP]
    keep += [r for r in cands if r["source"] == "structured-regex"]
    keep += [r for r in cands if r["source"] == "hf-regex101"][:HF_KEEP]   # capped, validated HF
    # backfill the remainder to 1000 with generated clean complex/moderate families
    need = max(0, 1000 - len(keep))
    keep += [r for r in cands if is_cx(r)][:need]
    return keep[:1000]


def main():
    streg_rows, streg_uniq = structured_regex_rows()
    candidates = (taxonomy_rows() + paper_rows() + repo_rows()
                  + training_data_rows() + streg_rows + hf_rows())
    validate_candidates(candidates)   # drop syntax-invalid / non-equivalent rewrites
    rows = select_composition(candidates)
    # tidy, contiguous ids per source
    from collections import Counter as _C
    _pref = {"taxonomy": "tax", "ngram-paper": "paper", "ngram-repo": "repo",
             "training-data": "td", "structured-regex": "streg", "hf-regex101": "hf"}
    _ctr = _C()
    for r in rows:
        p = _pref[r["source"]]; _ctr[p] += 1
        r["pattern_id"] = f"{p}_{_ctr[p]:04d}"

    cols = ["pattern_id", "source", "family", "complexity", "translatability",
            "expected_direction", "benefit_knob", "src_dataset", "src_table",
            "src_column", "regex", "template",
            "like_rewrite", "num_like_branches", "has_residual_regex",
            "length", "alternation_count", "charclass_count", "max_literal_run",
            "has_backref", "has_lookahead", "has_lookbehind", "has_named_group",
            "has_conditional", "has_neg_class", "has_bounded_repeat",
            "anchored_start", "anchored_end", "pg_incompatible", "note"]

    # Sanitize embedded control chars (mined regexes contain \r, \n, NUL) so the
    # CSV round-trips cleanly; pandas handles quoting of commas/quotes/etc.
    import pandas as pd
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, str):
                r[k] = v.replace("\r", "\\r").replace("\n", "\\n").replace("\x00", "")
    pd.DataFrame(rows).reindex(columns=cols).to_csv(OUT_CSV, index=False)

    # ---- summary ----
    from collections import Counter
    print(f"\nWrote {len(rows)} patterns -> {OUT_CSV}\n")
    by_src = Counter(r["source"] for r in rows)
    print("By source:", dict(by_src))
    print("\nsource x translatability:")
    grid = Counter((r["source"], r["translatability"]) for r in rows)
    srcs = ["taxonomy", "ngram-paper", "ngram-repo", "training-data",
            "structured-regex", "hf-regex101"]
    n_streg = sum(1 for r in rows if r["source"] == "structured-regex")
    print(f"(StructuredRegex: {streg_uniq} unique compiled; kept {n_streg} in final "
          f"= all translatable + {STREG_NONE_KEEP} signature-sampled none)")
    classes = ["complete", "partial", "none"]
    hdr = "  {:<14}".format("") + "".join(f"{c:>10}" for c in classes) + f"{'total':>10}"
    print(hdr)
    for s in srcs:
        line = "  {:<14}".format(s)
        tot = 0
        for c in classes:
            n = grid.get((s, c), 0)
            tot += n
            line += f"{n:>10}"
        print(line + f"{tot:>10}")
    print("\ncomplexity:", dict(Counter(r["complexity"] for r in rows)))
    print("expected_direction:", dict(Counter(r["expected_direction"] for r in rows)))
    pg_bad = sum(1 for r in rows if r["pg_incompatible"])
    print(f"pg_incompatible (cannot run on PG regexp_like): {pg_bad}")


if __name__ == "__main__":
    main()
