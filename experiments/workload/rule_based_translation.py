import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import re
import select
import sre_parse
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

def split_at_top_level_or(pattern):
    subpatterns = []
    current = ''
    stack = []
    escaped = False
    for c in pattern:
        if escaped:
            current += c
            escaped = False
        elif c == '\\':
            current += c
            escaped = True
        elif c == '(':
            stack.append(c)
            current += c
        elif c == ')':
            if stack:
                stack.pop()
            current += c
        elif c == '|' and not stack:
            subpatterns.append(current)
            current = ''
        else:
            current += c
    if current:
        subpatterns.append(current)
    return subpatterns

def escape_literal_char(c):
    if c in ['\\', '_', '%']:
        return '\\' + c
    elif c == "'":
        return "'"
    else:
        return c

# ---------- regex (fallback) serializer helpers ----------

_REGEX_META = r'.^$*+?{}[]\|()'

def _re_escape_literal(ch: str) -> str:
    return ('\\' + ch) if ch in _REGEX_META else ch

def _src_from_tokens(tokens) -> str:
    """Serialize a parsed SRE token list to regex source."""
    out = []
    for op, arg in tokens:
        if op == sre_parse.LITERAL:
            out.append(_re_escape_literal(chr(arg)))

        elif op == sre_parse.ANY:
            out.append('.')

        elif op == sre_parse.IN:
            neg = False
            parts = []
            for item in arg:
                if item[0] == sre_parse.NEGATE:
                    neg = True
                elif item[0] == sre_parse.LITERAL:
                    parts.append(_re_escape_literal(chr(item[1])))
                elif item[0] == sre_parse.RANGE:
                    a = _re_escape_literal(chr(item[1][0]))
                    b = _re_escape_literal(chr(item[1][1]))
                    parts.append(f'{a}-{b}')
                else:
                    return '.'
            body = ''.join(parts)
            out.append('[' + ('^' if neg else '') + body + ']')

        elif op == sre_parse.SUBPATTERN:
            sub = _src_from_tokens(arg[3])
            out.append('(' + sub + ')')

        elif op == sre_parse.BRANCH:
            _, options = arg
            alts = [ _src_from_tokens(opt) for opt in options ]
            out.append('(?:' + '|'.join(alts) + ')')

        elif op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            minr, maxr, sub = arg
            # Preserve laziness when re-serializing a residual regex fallback.
            lazy = '?' if op == sre_parse.MIN_REPEAT else ''

            # Can we use a "simple" atom (no non-capturing wrapper)?
            simple = False
            inner_src = ''
            if len(sub) == 1:
                t_op, t_arg = sub[0]
                if t_op == sre_parse.LITERAL:
                    inner_src = _re_escape_literal(chr(t_arg)); simple = True
                elif t_op == sre_parse.ANY:
                    inner_src = '.'; simple = True
                elif t_op == sre_parse.IN:
                    neg = False
                    parts = []
                    for item in t_arg:
                        if item[0] == sre_parse.NEGATE:
                            neg = True
                        elif item[0] == sre_parse.LITERAL:
                            parts.append(_re_escape_literal(chr(item[1])))
                        elif item[0] == sre_parse.RANGE:
                            a = _re_escape_literal(chr(item[1][0]))
                            b = _re_escape_literal(chr(item[1][1]))
                            parts.append(f'{a}-{b}')
                        else:
                            parts.append('.')
                    inner_src = '[' + ('^' if neg else '') + ''.join(parts) + ']'
                    simple = True
                elif t_op == sre_parse.SUBPATTERN:
                    inner_src = '(' + _src_from_tokens(t_arg[3]) + ')'
                    simple = True

            if not inner_src:
                inner_src = _src_from_tokens(sub)

            def q(s, quant):
                return s + quant if simple else '(?:' + s + ')' + quant

            if minr == 0 and maxr == sre_parse.MAXREPEAT:
                out.append(q(inner_src, '*' + lazy))
            elif minr == 1 and maxr == sre_parse.MAXREPEAT:
                out.append(q(inner_src, '+' + lazy))
            elif minr == 0 and maxr == 1:
                out.append(q(inner_src, '?' + lazy))
            elif minr == maxr:
                out.append(q(inner_src, '{' + str(minr) + '}' + lazy))
            else:
                max_part = '' if maxr == sre_parse.MAXREPEAT else str(maxr)
                out.append(q(inner_src, '{' + f'{minr},{max_part}' + '}' + lazy))

        elif op == sre_parse.AT:
            if arg in (sre_parse.AT_BEGINNING, sre_parse.AT_BEGINNING_STRING):
                out.append('^')
            elif arg == sre_parse.AT_END:
                out.append('$')
            else:
                out.append('')
        else:
            out.append('')
    return ''.join(out)


def _regexp_like_pattern():
    # Match REGEXP_LIKE(column, 'pattern') and REGEXP_LIKE(column, "pattern") forms.
    # We keep the pattern capture permissive because some inputs are already malformed
    # SQL strings when they reach the translator.
    # The content match allows doubled quotes ('' or "") so patterns that contain a
    # quote (escaped in SQL) are captured whole instead of being truncated at the
    # first quote (which previously mis-declared such patterns untranslatable).
    return r"""REGEXP_LIKE\s*\(\s*([A-Za-z0-9_\.]+)\s*,\s*(['"])((?:\2\2|(?!\2).)*)\2\s*(?:,\s*(['"])((?:\4\4|(?!\4).)*)\4\s*)?\)"""


def _unescape_sql_quoted_text(text: str, quote_char: str) -> str:
    if quote_char == '"':
        return text.replace('""', '"')
    return text.replace("''", "'")


def _simplify_regex_source(pattern: str) -> str:
    """Apply a few safe source-level normalizations before parsing."""
    # \s+(?!\S) is equivalent to \s+ because the lookahead only rejects a
    # following non-whitespace character, which \s+ cannot consume anyway.
    pattern = re.sub(r"\\s\+\(\?!\\S\)", r"\\s+", pattern)
    return pattern

# --- convert current LIKE fragment back to a regex prefix (safety net) ---
def _like_prefix_to_regex(like_fragment: str) -> str:
    """
    Best-effort conversion of the LIKE-side prefix we've built so far into a regex.
    Handles:
      %  -> .*
      _  -> .
      \\% -> %
      \\_ -> _
      ''  -> '  (SQL quote escaping)
      other chars -> escaped if regex meta
    """
    out = []
    i = 0
    while i < len(like_fragment):
        c = like_fragment[i]
        if c == '\\' and i + 1 < len(like_fragment):
            # LIKE escape sequence
            nxt = like_fragment[i+1]
            if nxt in ['%', '_', '\\']:
                out.append(_re_escape_literal(nxt))
                i += 2
                continue
        if c == '%':
            out.append('.*')
        elif c == '_':
            out.append('.')
        elif c == "'":
            # SQL '' -> literal '
            if i + 1 < len(like_fragment) and like_fragment[i+1] == "'":
                out.append(_re_escape_literal("'"))
                i += 2
                continue
            else:
                out.append(_re_escape_literal("'"))
        else:
            out.append(_re_escape_literal(c))
        i += 1
    return ''.join(out)

# ---------------- pattern object ----------------

class Pattern:
    def __init__(self, pattern_str, anchored_start=False, anchored_end=False):
        self.pattern_str = pattern_str          # LIKE-side fragment
        self.regex_str = ''                     # exact regex shadow so far
        self.anchored_start = anchored_start
        self.anchored_end = anchored_end
        self.exclusions = []                    # for [^...] handling (LIKE)
        self.fallback_regexes = []              # list[str]: branch-local fallbacks
        self.suppress_like = False              # if True, do not emit LIKE for this path

    def clone(self):
        p = Pattern(self.pattern_str, self.anchored_start, self.anchored_end)
        p.regex_str = self.regex_str
        p.exclusions = [dict(x) for x in self.exclusions]
        p.fallback_regexes = list(self.fallback_regexes)
        p.suppress_like = self.suppress_like
        return p

def _append_like_and_regex(pats, like_frag: str, regex_frag: str):
    """Append fragments to both LIKE and regex shadows (and extend any in-progress fallbacks)."""
    for pat in pats:
        pat.pattern_str += like_frag
        pat.regex_str += regex_frag
        if pat.fallback_regexes:
            for i in range(len(pat.fallback_regexes)):
                pat.fallback_regexes[i] += regex_frag

def _process_subpattern(parsed_pattern, is_top_level=True, branch_start=True):
    """
    Returns (patterns, fully_translated)
    - patterns: list[Pattern] with LIKE fragments + regex shadows + branch fallbacks
    - fully_translated: False if any part needed regex fallback
    """
    patterns = [Pattern('')]
    fully_translated = True
    path_start = branch_start

    for token in parsed_pattern:
        op, arg = token

        if op == sre_parse.LITERAL:
            ch = chr(arg)
            _append_like_and_regex(
                patterns,
                escape_literal_char(ch),
                _re_escape_literal(ch)
            )
            path_start = False

        elif op == sre_parse.ANY:
            # '.' -> '_' in LIKE ; '.' in regex
            _append_like_and_regex(patterns, '_', '.')
            path_start = False

        elif op == sre_parse.AT:
            if arg == sre_parse.AT_END:
                for p in patterns:
                    p.anchored_end = True
                    p.regex_str += '$'
                    for i in range(len(p.fallback_regexes)):
                        p.fallback_regexes[i] += '$'
            elif arg in (sre_parse.AT_BEGINNING, sre_parse.AT_BEGINNING_STRING):
                for p in patterns:
                    p.anchored_start = True
                    p.regex_str = '^' + p.regex_str
                    for i in range(len(p.fallback_regexes)):
                        p.fallback_regexes[i] = '^' + p.fallback_regexes[i]
            else:
                return [], False

        elif op == sre_parse.IN:
            chars = []
            negated = False
            for item in arg:
                if item[0] == sre_parse.NEGATE:
                    negated = True
                elif item[0] == sre_parse.LITERAL:
                    chars.append(chr(item[1]))
                elif item[0] == sre_parse.RANGE:
                    a = chr(item[1][0]); b = chr(item[1][1])
                    chars.extend([chr(c) for c in range(ord(a), ord(b) + 1)])
                else:
                    return [], False

            if negated:
                # All negated character classes [^...] are not convertible to LIKE
                return [], False
            else:
                new_patterns = []
                for pat in patterns:
                    for c in chars:
                        p2 = pat.clone()
                        _append_like_and_regex([p2], escape_literal_char(c), _re_escape_literal(c))
                        new_patterns.append(p2)
                patterns = new_patterns
            path_start = False

        elif op == sre_parse.NOT_LITERAL:
            # negated single literal (e.g. [^e] sometimes parsed as NOT_LITERAL)
            # Old behavior translated this into LIKE + NOT LIKE exclusions.
            # We now treat all negated classes as non-translatable and fall back to regex.
            #
            # ch = chr(arg)
            # new_patterns = []
            # for pat in patterns:
            #     p2 = pat.clone()
            #     position = len(p2.pattern_str)
            #     # LIKE '_' and regex '[^x]'
            #     _append_like_and_regex([p2], '_', '[^' + _re_escape_literal(ch) + ']')
            #     p2.exclusions.append({'position': position, 'chars': [ch]})
            #     new_patterns.append(p2)
            # patterns = new_patterns
            # path_start = False
            return [], False

        elif op == sre_parse.SUBPATTERN:
            subp = arg[3]
            subpatterns, ok = _process_subpattern(
                subp,
                is_top_level=False,
                branch_start=path_start,
            )
            if not subpatterns:
                return [], False

            new_patterns = []
            for pat in patterns:
                base_len = len(pat.pattern_str)
                for subpat in subpatterns:
                    p2 = Pattern(
                        pat.pattern_str + subpat.pattern_str,
                        pat.anchored_start or subpat.anchored_start,
                        pat.anchored_end or subpat.anchored_end,
                    )
                    p2.regex_str = pat.regex_str + subpat.regex_str
                    p2.exclusions = pat.exclusions.copy()
                    for ex in subpat.exclusions:
                        adj = {'position': ex['position'] + base_len, 'chars': ex['chars']}
                        p2.exclusions.append(adj)
                    p2.fallback_regexes = list(pat.fallback_regexes) + list(subpat.fallback_regexes)
                    p2.suppress_like = pat.suppress_like or subpat.suppress_like
                    new_patterns.append(p2)

            patterns = new_patterns
            path_start = False
            if not ok:
                fully_translated = False

        elif op == sre_parse.BRANCH:
            _, options = arg
            had_any = False
            had_untrans = False
            collected = []

            for option in options:
                subpatterns, ok = _process_subpattern(option, is_top_level=False, branch_start=path_start)
                if subpatterns:
                    # Translatable option(s): combine
                    for pat in patterns:
                        base_len = len(pat.pattern_str)
                        for subpat in subpatterns:
                            p2 = Pattern(
                                pat.pattern_str + subpat.pattern_str,
                                pat.anchored_start or subpat.anchored_start,
                                pat.anchored_end or subpat.anchored_end
                            )
                            p2.regex_str = pat.regex_str + subpat.regex_str
                            p2.exclusions = pat.exclusions.copy()
                            for ex in subpat.exclusions:
                                adj = {'position': ex['position'] + base_len, 'chars': ex['chars']}
                                p2.exclusions.append(adj)
                            p2.fallback_regexes = list(pat.fallback_regexes) + list(subpat.fallback_regexes)
                            p2.suppress_like = pat.suppress_like or subpat.suppress_like
                            collected.append(p2)
                    had_any = True
                    if not ok:
                        had_untrans = True
                else:
                    # Untranslatable option: suppress LIKE and fold the option's regex into
                    # this path's complete regex shadow. Subsequent nodes (the suffix after
                    # the group) are appended to regex_str by _append_like_and_regex, and the
                    # outer prefix is prepended when this subpattern is combined upward, so at
                    # assembly time regex_str is the exact, self-contained regex for the path.
                    piece = _src_from_tokens(option)
                    for pat in patterns:
                        p2 = pat.clone()
                        p2.suppress_like = True
                        prefix = p2.regex_str if p2.regex_str else _like_prefix_to_regex(p2.pattern_str)
                        p2.regex_str = prefix + piece
                        collected.append(p2)
                    had_untrans = True

            if not had_any and not collected:
                return [], False

            patterns = collected
            path_start = False
            if had_untrans:
                fully_translated = False

        elif op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            # Lazy quantifiers (MIN_REPEAT: .*? .+? ??) match the SAME set of strings
            # as their greedy forms under a boolean REGEXP_LIKE membership test --
            # laziness only changes which match is found, not whether one exists --
            # so they translate to LIKE identically.
            minr, maxr, sub = arg
            # Only LIKE-map '.*' -> '%'
            # Map '.*' -> '%' (zero-or-more ANY)
            if minr == 0 and maxr == sre_parse.MAXREPEAT:
                if len(sub) == 1 and sub[0][0] == sre_parse.ANY:
                    _append_like_and_regex(patterns, '%', '.*')
                    path_start = False
                else:
                    return [], False
            # Map '.+' -> '_%' (one-or-more ANY)
            elif minr == 1 and maxr == sre_parse.MAXREPEAT:
                if len(sub) == 1 and sub[0][0] == sre_parse.ANY:
                    # LIKE: one-or-more arbitrary chars.
                    for pat in patterns:
                        like_fragment = '_%'
                        if path_start and not pat.anchored_start and len(pat.pattern_str) == 0:
                            like_fragment = '%_'

                        pat.pattern_str += like_fragment
                        pat.regex_str += '.+'
                        if pat.fallback_regexes:
                            for i in range(len(pat.fallback_regexes)):
                                pat.fallback_regexes[i] += '.+'
                    path_start = False
                else:
                    return [], False
            elif minr == 0 and maxr == 1:
                subpatterns, ok = _process_subpattern(sub, is_top_level=False, branch_start=path_start)
                if not subpatterns:
                    return [], False
                new_patterns = []
                for pat in patterns:
                    # without the optional subpattern
                    new_patterns.append(pat.clone())
                    # with the optional subpattern: merge exclusions from the subpattern
                    base_len = len(pat.pattern_str)
                    for subpat in subpatterns:
                        p2 = Pattern(
                            pat.pattern_str + subpat.pattern_str,
                            pat.anchored_start or subpat.anchored_start,
                            pat.anchored_end or subpat.anchored_end
                        )
                        p2.regex_str = pat.regex_str + subpat.regex_str
                        # start with a copy of the parent's exclusions
                        p2.exclusions = pat.exclusions.copy()
                        # adjust and append exclusions from the subpattern (position offset)
                        for ex in subpat.exclusions:
                            adj = {'position': ex['position'] + base_len, 'chars': ex['chars']}
                            p2.exclusions.append(adj)
                        p2.fallback_regexes = list(pat.fallback_regexes) + list(subpat.fallback_regexes)
                        p2.suppress_like = pat.suppress_like or subpat.suppress_like
                        new_patterns.append(p2)
                patterns = new_patterns
                path_start = False
                if not ok:
                    fully_translated = False
            else:
                # e.g., '+' / '{m,}' not LIKE-expressible
                return [], False

        else:
            return [], False

    return patterns, fully_translated

def escape_like_pattern(s):
    return s.replace("'", "''")

def _pattern_to_like_clauses(pat: Pattern, colname: str):
    lp = pat.pattern_str
    escaped_lp = escape_like_pattern(lp)

    if not pat.anchored_start and not escaped_lp.startswith('%'):
        escaped_lp = '%' + escaped_lp
    # endswith('%') is a CHARACTER test and an escaped literal percent ends with '%',
    # which suppressed the closing wildcard (see RuleBased/regex_translator.py).
    if not pat.anchored_end:
        escaped_lp = escaped_lp + '%'

    escape_clause = " ESCAPE '\\'" if '\\' in escaped_lp else ""
    positives = [f"{colname} LIKE '{escaped_lp}'{escape_clause}"]

    negs = []
    for exclusion in pat.exclusions:
        for ch in exclusion['chars']:
            neg_pattern = list(lp)
            pos = exclusion['position']
            neg_pattern[pos] = escape_literal_char(ch)
            neg_pattern_str = ''.join(neg_pattern)
            escaped_neg = escape_like_pattern(neg_pattern_str)
            if not pat.anchored_start and not escaped_neg.startswith('%'):
                escaped_neg = '%' + escaped_neg
            if not pat.anchored_end:                      # see above: endswith is unsafe
                escaped_neg = escaped_neg + '%'
            escape_clause_neg = " ESCAPE '\\'" if '\\' in escaped_neg else ""
            negs.append(f"{colname} NOT LIKE '{escaped_neg}'{escape_clause_neg}")

    if negs:
        return [f"(({positives[0]}) AND {' AND '.join(negs)})"]
    else:
        return [f"({positives[0]})"]

def regex_to_like(pattern):
    pattern = _simplify_regex_source(pattern)

    # Normalize Oracle POSIX classes first
    posix_map = {
        r'[[:upper:]]': '[A-Z]',
        r'[[:lower:]]': '[a-z]',
        r'[[:digit:]]': '[0-9]',
        r'[[:alnum:]]': '[A-Za-z0-9]',
        r'[[:alpha:]]': '[A-Za-z]',
        r'[[:punct:]]': '[-!\"#$%&\'()*+,./:;<=>?@[\\]^_{|}~]'
    }
    for posix, replacement in posix_map.items():
        pattern = pattern.replace(posix, replacement)

    like_clauses = []
    regexp_fallbacks = set()

    all_translated = True
    any_translated = False

    for pi in split_at_top_level_or(pattern):
        pi = _simplify_regex_source(pi)
        try:
            parsed = sre_parse.parse(pi)
        except Exception:
            regexp_fallbacks.add(pi)
            all_translated = False
            continue

        patterns, ok = _process_subpattern(parsed)
        if not patterns:
            regexp_fallbacks.add(pi)
            all_translated = False
            continue

        # Each path is atomic: a translatable path emits one LIKE; a suppressed path is
        # kept whole as its (now self-contained) regex shadow. No context reconstruction.
        for pat in patterns:
            if not pat.suppress_like:
                like_clauses.extend(_pattern_to_like_clauses(pat, "COL"))
            elif pat.regex_str:
                regexp_fallbacks.add(pat.regex_str)

        if not ok:
            all_translated = False
        else:
            any_translated = True

    # De-dup LIKEs while preserving order
    like_part = ' OR '.join(dict.fromkeys(like_clauses))
    regex_part = ' OR '.join(f"REGEXP_LIKE(COL, '{r}')" for r in sorted(regexp_fallbacks))

    if like_part and not regex_part:
        return like_part, 'complete translation'
    if like_part and regex_part:
        return f"{like_part} OR {regex_part}", 'partial translation'
    if regex_part:
        return regex_part, 'not possible to translate to LIKE'
    return None, 'not possible to translate to LIKE'

# 

def translate_query_with_status(query: str):
    pat = _regexp_like_pattern()
    statuses = []

    def repl(m):
        col = m.group(1)
        rgx_quote = m.group(2)
        rgx_sql = m.group(3)
        rgx = _unescape_sql_quoted_text(rgx_sql, rgx_quote)
        like_expr, status = regex_to_like(rgx)
        statuses.append(status)
        return like_expr.replace("COL", col) if like_expr else m.group(0)

    rewritten = re.sub(pat, repl, query, flags=re.IGNORECASE)

    if not statuses:
        overall_status = 'no regexp_like found'
    elif all(status == 'complete translation' for status in statuses):
        overall_status = 'complete translation'
    elif any(status == 'partial translation' for status in statuses):
        overall_status = 'partial translation'
    elif any(status == 'not possible to translate to LIKE' for status in statuses):
        overall_status = 'not possible to translate to LIKE'
    else:
        overall_status = statuses[0]

    return rewritten, overall_status

def translate_query(query: str) -> str:
    pat = _regexp_like_pattern()

    def repl(m):
        col = m.group(1)
        rgx_quote = m.group(2)
        rgx_sql = m.group(3)
        # convert SQL-escaped quotes to real quotes for the regex parser
        rgx = _unescape_sql_quoted_text(rgx_sql, rgx_quote)

        like_expr, _ = regex_to_like(rgx)
        return like_expr.replace("COL", col) if like_expr else m.group(0)
        # SQL Server: add COLLATE Latin1_General_CS_AS for case-sensitive comparison
        #if like_expr:
         #   like_expr = like_expr.replace("COL", col)
          #  # Wrap column with COLLATE clause for SQL Server case-sensitivity
           # like_expr = like_expr.replace(col, f"{col} COLLATE Latin1_General_CS_AS")
            #return like_expr
        #return m.group(0)
    return re.sub(pat, repl, query, flags=re.IGNORECASE)



def read_queries_from_file(filename):
    """Read queries from a text file and return a list of queries."""
    with open(filename, 'r', encoding='utf-8') as f:
        content = f.read().strip()

    # If the file uses ';' terminators, split on that; otherwise split per line.
    if ';' in content:
        queries = [q.strip() for q in content.split(';') if q.strip()]
    else:
        queries = [ln.strip() for ln in content.splitlines() if ln.strip()]

    return queries



def write_output_to_file(filename, data):
    """Write the given data string to a file."""
    with open(filename, 'w', encoding='utf-8') as f:
        f.write(data)


def main():
    input_file = os.environ.get("RELIC_INPUT", "q.txt")
    output_file = os.environ.get("RELIC_OUTPUT", "rulebased_output.txt")

    try:
        queries = read_queries_from_file(input_file)
    except FileNotFoundError:
        print(f"Error: {input_file} not found.")
        return

    # Ensure output directory exists (optional but useful)
    import os
    os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as out:
        for i, q in enumerate(queries, 1):
            try:
                rewritten = translate_query(q)
            except Exception as e:
                # Don’t lose progress if one query fails
                rewritten = q
                print(f"[{i}] ERROR during conversion: {e}\n   original: {q}")

            # Print to console
            print(f"[{i}] {rewritten}")

            # Write immediately to file (one per line)
            out.write(rewritten + "\n")
            out.flush()  # force write to disk each time

    print(f"\nDone. Output written to {output_file}")


if __name__ == "__main__":
    # main()
    # # select * from protein_seq where regexp_like(sequence,'[DEQGSTALMKRH][LIVMFYSTAC][GNQ][LIVMFYAG][DNEKHS]S[LIVMST][^PCFY][STAGCPQLIVMF][LIVMATN][DENQGTAKRHLM][LIVMWSTA][LIVGSTACR][^LPIY][^VY][LIVMFA]')
    query = translate_query(
        r"select * from lineitem where REGEXP_LIKE(l_comment, '(overturned|jackknifed)[^.]{0,30}(I-[0-9]{1,3}|US-[0-9]{1,3})')"
    )
    print(query)
