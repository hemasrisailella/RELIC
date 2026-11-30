import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import os
"""
Locked target columns for the regex->LIKE run matrix (20 columns / 11 datasets).
Each of the 1000 library patterns is instantiated + run against every column.
`kind` drives pattern->column routing and the tokenizer used for vocab mining.
PostgreSQL creds: localhost / postgres / postgres.
"""

# id, dataset, db, table, column, kind
TARGET_COLUMNS = [
    # ---- free prose (English / pseudo-English sentences) ----
    ("tpch_l_comment",   "tpch",     "tpch_10gb",   "lineitem",      "l_comment",       "prose"),
    ("tpch_o_comment",   "tpch",     "tpch_10gb",   "orders",        "o_comment",       "prose"),
    ("tpcds_item_desc",  "tpcds",    "tpc_ds_10gb", "item",          "i_item_desc",     "prose"),
    ("dsb_item_desc",    "dsb",      "dsb_10gb",    "item",          "i_item_desc",     "prose"),
    ("usacc_desc",       "us_acc",   "us_acc",      "us_accidents",  "description",     "prose"),
    # DROPPED: NVARCHAR(MAX), 10,000 chars -- over the 850-char index key limit.
    # All 1,000 patterns now route to this dataset's indexed column instead.
    # ("enron_body",       "enron",    "enron",       "emails",        "body",            "prose"),
    ("webpages_content", "webpages", "webpages",    "pages",         "content",         "prose"),
    ("bird_content",     "bird",     "bird",        "bird_text",     "content",         "prose"),
    # ---- titles ----
    ("dblp_title",       "dblp",     "dblp",        "dblp_large",    "title",           "title"),
    ("imdb_title",       "imdb",     "imdb",        "title_basics",  "primarytitle",    "title"),
    # ---- person names ----
    # DROPPED: NVARCHAR(MAX), 1,965 chars -- over the 850-char index key limit.
    # All 1,000 patterns now route to this dataset's indexed column instead.
    # ("dblp_authors",     "dblp",     "dblp",        "dblp_large",    "authors",         "name"),
    ("imdb_name",        "imdb",     "imdb",        "name_basics",   "primaryname",     "name"),
    ("tpcds_lastname",   "tpcds",    "tpc_ds_10gb", "customer",      "c_last_name",     "name"),
    # ---- word vocab (short structured) ----
    ("tpch_p_name",      "tpch",     "tpch_10gb",   "part",          "p_name",          "vocab"),
    ("tpcds_prod_name",  "tpcds",    "tpc_ds_10gb", "item",          "i_product_name",  "vocab"),
    # ---- email ----
    ("tpcds_email",      "tpcds",    "tpc_ds_10gb", "customer",      "c_email_address", "email"),
    # ---- phone ----
    ("tpch_c_phone",     "tpch",     "tpch_10gb",   "customer",      "c_phone",         "phone"),
    # ---- short prose (email subjects) ----
    ("enron_subject",    "enron",    "enron",       "emails",        "subject",         "prose"),
    # ---- biological sequence ----
    ("prosite_seq",      "prosite",  "prosite",     "protein_seq",   "sequence",        "protein"),
    # dna dropped from the run roster: 23k x 200bp -> queries run in single-digit ms
    # (below the timing noise floor), so speedup labels are unreliable. DB kept loaded.
]

# tokenizer per kind: word-level for text, k-mer for sequences
KIND_TOKENIZER = {
    "prose": "word", "title": "word", "name": "word", "vocab": "word",
    "email": "word", "phone": "word", "protein": "kmer", "dna": "kmer",
}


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


PG = _pg_creds()
