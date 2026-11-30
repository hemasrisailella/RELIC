import re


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
