from __future__ import annotations
import json, math, os
from collections import Counter

N_SAMPLE, MAXLEN = 5000, 4000
METACHARS = set(".*+?[](){}|^$\\")


def trigrams(s: str) -> set:
    return {s[i:i + 3] for i in range(len(s) - 2)}


def literal_fragments(rx: str) -> list:
    """Runs of at least two non-metacharacters in the pattern text (as in the training features)."""
    out, cur = [], []
    for ch in rx or "":
        if ch in METACHARS:
            if len(cur) >= 2:
                out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if len(cur) >= 2:
        out.append("".join(cur))
    return out


def _q(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


class ColumnProfiler:
    """Profiles a column the first time it is asked for, then answers from memory.

    profiles / samples_dir pin a column's profile to stored values instead of reading the table: `profiles` maps
    "<name>.<table>.<column>" to the statistics above (data/gate/column_profiles.json), `samples_dir` holds the
    trigram sample as <name>.<table>.<column>.json (data/gate/column_samples/), and `name_of` maps a database to the
    <name> those files use (e.g. tpch_10gb -> tpch). That is how the gate's training features were computed; a column missing from them is profiled live."""

    def __init__(self, profiles: dict | None = None, samples_dir: str | None = None, name_of: dict | None = None):
        self._cache = {}
        self.profiles, self.samples_dir, self.name_of = profiles or {}, samples_dir, name_of or {}

    def profile(self, conn, database: str, table: str, column: str) -> dict:
        key = (database.lower(), table.lower(), column.lower())
        if key not in self._cache:
            self._cache[key] = self._stored(database, table, column) or self._build(conn, table, column)
        return self._cache[key]

    def _stored(self, database, table, column):
        name = f"{self.name_of.get(database, database)}.{table}.{column}"
        sp = os.path.join(self.samples_dir, name + ".json") if self.samples_dir else ""
        if name not in self.profiles or not os.path.exists(sp):
            return None
        p = dict(self.profiles[name])
        rnd = [(x or "")[:MAXLEN] for x in json.load(open(sp, encoding="utf-8"))]
        tri = Counter()
        for x in rnd:
            tri.update(trigrams(x))
        ntri = max(len(rnd), 1)
        out = {k: (float("nan") if p.get(k) is None else float(p[k]))
               for k in ("reltuples", "avg_len", "max_len", "alphabet", "char_entropy", "n_distinct", "null_frac")}
        out.update(trigram_freq={k: v / ntri for k, v in tri.items()}, n_trigram_sample=ntri, stored=name)
        return out

    @staticmethod
    def _sample(cur, t, c, randomized):
        order = " ORDER BY NEWID()" if randomized else ""
        rows = []
        try:
            cur.execute(f"SELECT TOP {N_SAMPLE} CAST({c} AS NVARCHAR(MAX)) FROM {t} "
                        f"TABLESAMPLE ({N_SAMPLE * 3} ROWS) WHERE {c} IS NOT NULL{order}")
            rows = [r[0] for r in cur.fetchall()]
        except Exception:
            rows = []
        if len(rows) < min(N_SAMPLE, 1000):            # small tables: TABLESAMPLE returns too few
            cur.execute(f"SELECT TOP {N_SAMPLE} CAST({c} AS NVARCHAR(MAX)) FROM {t} WHERE {c} IS NOT NULL{order}")
            rows = [r[0] for r in cur.fetchall()]
        return rows

    def _build(self, conn, table, column):
        cur = conn.cursor(); t, c = _q(table), _q(column)
        cur.execute("SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id = OBJECT_ID(?) AND p.index_id IN (0, 1)", table)
        reltuples = float(cur.fetchone()[0] or 0)
        raw = self._sample(cur, t, c, randomized=False)
        cur.execute(f"SELECT COUNT_BIG(*), COUNT_BIG({c}), AVG(CAST(DATALENGTH({c}) / 2.0 AS FLOAT)), "
                    f"MAX(DATALENGTH({c}) / 2) FROM {t}")
        n_rows, n_nonnull, avg_len, max_len = cur.fetchone()
        trunc = [(s or "")[:MAXLEN] for s in raw]
        chars = Counter("".join(trunc[:3000])); total = sum(chars.values()) or 1
        entropy = -sum((k / total) * math.log2(k / total) for k in chars.values())
        n_distinct = reltuples * (len(set(raw)) or 1) / max(len(raw), 1) if raw else float("nan")
        rnd = [(x or "")[:MAXLEN] for x in self._sample(cur, t, c, randomized=True)]
        tri = Counter()
        for x in rnd:
            tri.update(trigrams(x))
        ntri = max(len(rnd), 1)
        return dict(reltuples=reltuples, avg_len=float(avg_len or 0.0), max_len=int(max_len or 0), alphabet=len(chars),
                    char_entropy=entropy, n_distinct=float(n_distinct),
                    null_frac=((n_rows - n_nonnull) / float(n_rows)) if n_rows else 0.0,
                    trigram_freq={k: v / ntri for k, v in tri.items()}, n_trigram_sample=ntri)


def trigram_features(pattern: str, prof: dict) -> dict:
    """min / mean sample frequency of the trigrams of the pattern's literal fragments, and their number."""
    tf, ntri = prof["trigram_freq"], prof["n_trigram_sample"]
    pt = set()
    for frag in literal_fragments(pattern):
        pt |= trigrams(frag)
    fr = [tf.get(t, 1.0 / ntri) for t in pt] or [1.0 / ntri]
    return dict(min_trigram_freq=min(fr), mean_trigram_freq=sum(fr) / len(fr), n_pattern_trigrams=float(len(pt)))
