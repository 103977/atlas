"""
Admin actions, reachable ONLY by direct Lambda invocation (never via HTTP):

  {"atlas_admin": "migrate"}             create missing atlas_* tables (idempotent, no drops)
  {"atlas_admin": "load_cpc_titles"}     upsert CPC subclass titles from bundled cpc_subclasses.txt
  {"atlas_admin": "refresh_cpc_stats"}   recompute patent/family counts per CPC subclass (slow)
  {"atlas_admin": "schema_status"}       list atlas_* tables with row estimates
"""
import os
import re
import time

import db

HERE = os.path.dirname(os.path.abspath(__file__))


def migrate():
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as f:
        sql = f.read()
    db.execute_script(sql)
    return schema_status()


def schema_status():
    rows = db.query("""
        SELECT c.relname AS table_name, c.reltuples::bigint AS est_rows,
               pg_size_pretty(pg_total_relation_size(c.oid)) AS size
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema() AND c.relkind = 'r' AND c.relname LIKE 'atlas\\_%'
        ORDER BY c.relname
    """)
    return {"tables": rows}


_line_re = re.compile(r"^\s*([A-HY]\d\d[A-Z])\s*:\s*(.+?)\s*$")


def load_cpc_titles():
    path = os.path.join(HERE, "cpc_subclasses.txt")
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _line_re.match(line)
            if not m:
                continue
            code, title = m.group(1), m.group(2)
            rows.append((code, title, code[0], code[:3]))
    n = db.insert_many("""
        INSERT INTO atlas_cpc_subclass (cpc_subclass, title, section, cpc_class) VALUES %s
        ON CONFLICT (cpc_subclass) DO UPDATE SET title = EXCLUDED.title, section = EXCLUDED.section, cpc_class = EXCLUDED.cpc_class
    """, rows)
    return {"parsed": len(rows), "upserted": n}


def load_cpc_group_titles():
    """Upsert ~254k CPC group titles + hierarchy from the bundled cpc_groups.tsv.gz."""
    import gzip
    path = os.path.join(HERE, "cpc_groups.tsv.gz")
    version = None
    rows = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                m = re.search(r"title list (\S+)", line)
                version = m.group(1) if m else None
                continue
            p = line.rstrip("\n").split("\t")
            if len(p) < 6:
                continue
            sym, sub, level, parent, anc, title = p[:6]
            rows.append((sym, sub, int(level), parent or None, anc.split("|") if anc else [], title, version))
    t0 = time.time()
    db.set_statement_timeout(840_000)
    try:
        n = db.insert_many("""
            INSERT INTO atlas_cpc_group (cpc_group, cpc_subclass, level, parent_group, ancestors, title, scheme_version)
            VALUES %s
            ON CONFLICT (cpc_group) DO UPDATE SET cpc_subclass = EXCLUDED.cpc_subclass, level = EXCLUDED.level,
                parent_group = EXCLUDED.parent_group, ancestors = EXCLUDED.ancestors, title = EXCLUDED.title,
                scheme_version = EXCLUDED.scheme_version
        """, rows, page_size=5000)
        missing = db.query("""
            SELECT count(DISTINCT cpc_group) AS n FROM tech_group_stats t
            WHERE NOT EXISTS (SELECT 1 FROM atlas_cpc_group g WHERE g.cpc_group = t.cpc_group)
        """)
    finally:
        db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
    return {"parsed": len(rows), "upserted": n, "scheme_version": version, "seconds": round(time.time() - t0, 1),
            "corpus_groups_without_title": int(missing[0]["n"]) if missing else None}


def refresh_cpc_stats():
    t0 = time.time()
    db.set_statement_timeout(840_000)
    try:
        db.execute("""
            WITH p AS (
                SELECT cpc_subclass, count(DISTINCT patent_id) AS patents FROM patent_cpc GROUP BY cpc_subclass
            )
            UPDATE atlas_cpc_subclass t SET patent_count = p.patents, stats_updated_at = now()
            FROM p WHERE p.cpc_subclass = t.cpc_subclass
        """)
        t1 = time.time()
        db.execute("""
            WITH f AS (
                SELECT cpc_subclass, count(DISTINCT family_id) AS families FROM family_cpc_group GROUP BY cpc_subclass
            )
            UPDATE atlas_cpc_subclass t SET family_count = f.families, stats_updated_at = now()
            FROM f WHERE f.cpc_subclass = t.cpc_subclass
        """)
        t2 = time.time()
        # subclasses present in the corpus but missing from the title list
        missing = db.query("""
            SELECT DISTINCT pc.cpc_subclass FROM patent_cpc pc
            WHERE NOT EXISTS (SELECT 1 FROM atlas_cpc_subclass t WHERE t.cpc_subclass = pc.cpc_subclass)
            LIMIT 50
        """)
    finally:
        db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
    return {"patent_counts_seconds": round(t1 - t0, 1), "family_counts_seconds": round(t2 - t1, 1),
            "subclasses_in_corpus_without_title": [m["cpc_subclass"] for m in missing]}


ACTIONS = {
    "migrate": migrate,
    "schema_status": schema_status,
    "load_cpc_titles": load_cpc_titles,
    "load_cpc_group_titles": load_cpc_group_titles,
    "refresh_cpc_stats": refresh_cpc_stats,
}


def run(action: str):
    fn = ACTIONS.get(action)
    if not fn:
        return {"error": f"unknown admin action '{action}'", "available": sorted(ACTIONS)}
    try:
        return {"action": action, "ok": True, "result": fn()}
    except Exception as e:
        return {"action": action, "ok": False, "error": str(e)}
