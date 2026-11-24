"""
CPC reference lookups (spec 03_Sub_Agent_2 section 4.3: never guess a code, verify by tool).

GET /cpc/subclasses?q=battery         -> search subclass titles / codes
GET /cpc/subclasses/{code}            -> title, patent/family counts, corpus share, top groups
GET /cpc/groups?subclass=H01M&q=...   -> groups under a subclass with titles + family counts
GET /cpc/groups/search?q=...          -> trigram title search across all groups (optionally within subclasses)
GET /cpc/groups/{code}                -> group detail: title, ancestors, children, descendants, counts
POST /cpc/groups/expand               -> expand group codes to themselves + all descendants
"""
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db

router = APIRouter(prefix="/cpc", tags=["cpc"])


def _breadth(share: Optional[float]):
    if share is None:
        return "UNKNOWN"
    if share >= 0.05:
        return "BROAD"       # >= 5% of all patents in the corpus
    if share >= 0.01:
        return "MEDIUM"
    return "NARROW"


def _corpus_total():
    return db.query_one("SELECT count(*) AS n FROM patent_fulltext")["n"]


@router.get("/subclasses")
def search_subclasses(q: Optional[str] = Query(None, min_length=2), limit: int = Query(25, ge=1, le=1000)):
    total = _corpus_total()
    if q:
        # code prefix match, substring match, or trigram word similarity (handles battery/BATTERIES)
        rows = db.query("""
            SELECT cpc_subclass, title, section, cpc_class, patent_count, family_count,
                   CASE WHEN cpc_subclass ILIKE %s THEN 0 ELSE 1 END AS code_rank,
                   word_similarity(%s, title) AS sim
            FROM atlas_cpc_subclass
            WHERE cpc_subclass ILIKE %s OR title ILIKE %s OR word_similarity(%s, title) >= 0.5
            ORDER BY code_rank, sim DESC, patent_count DESC NULLS LAST
            LIMIT %s
        """, (q.upper() + "%", q, q.upper() + "%", f"%{q}%", q, limit))
    else:
        rows = db.query("""
            SELECT cpc_subclass, title, section, cpc_class, patent_count, family_count
            FROM atlas_cpc_subclass ORDER BY patent_count DESC NULLS LAST LIMIT %s
        """, (limit,))
    out = []
    for r in rows:
        share = (r["patent_count"] / total) if (r.get("patent_count") and total) else None
        out.append({
            "cpc_subclass": r["cpc_subclass"], "title": r["title"],
            "section": r["section"], "cpc_class": r["cpc_class"],
            "patent_count": r["patent_count"], "family_count": r["family_count"],
            "corpus_share": round(share, 5) if share is not None else None,
            "breadth": _breadth(share),
        })
    return {"query": q, "corpus_patents": int(total), "results": out}


@router.get("/subclasses/{code}")
def get_subclass(code: str):
    code = code.strip().upper()
    r = db.query_one("SELECT * FROM atlas_cpc_subclass WHERE cpc_subclass = %s", (code,))
    if not r:
        raise HTTPException(status_code=404, detail=f"CPC subclass {code} not in reference table")
    total = _corpus_total()
    share = (r["patent_count"] / total) if (r.get("patent_count") and total) else None
    groups = db.query("""
        SELECT t.cpc_group, g.title, g.level, t.families, t.total_ci FROM tech_group_stats t
        LEFT JOIN atlas_cpc_group g ON g.cpc_group = t.cpc_group
        WHERE t.cpc_subclass = %s ORDER BY t.families DESC LIMIT 20
    """, (code,))
    main_groups = db.query_one("SELECT count(*) AS n FROM atlas_cpc_group WHERE cpc_subclass = %s AND level = 0", (code,))
    return {
        **r,
        "corpus_share": round(share, 5) if share is not None else None,
        "breadth": _breadth(share),
        "verified_by_tool": True,
        "main_group_count": int(main_groups["n"]) if main_groups else None,
        "top_groups": groups,
        "stats_updated_at": r["stats_updated_at"].isoformat() if r.get("stats_updated_at") else None,
    }


@router.get("/groups")
def list_groups(subclass: str = Query(..., min_length=4, max_length=4),
                q: Optional[str] = None, level: Optional[int] = Query(None, ge=0),
                limit: int = Query(50, ge=1, le=500)):
    """Groups under one subclass with titles. Family counts come from tech_group_stats (corpus)."""
    subclass = subclass.upper()
    where, params = ["g.cpc_subclass = %s"], [subclass]
    if q:
        where.append("(g.cpc_group ILIKE %s OR g.title ILIKE %s OR word_similarity(%s, g.title) >= 0.4)")
        params += [f"{q}%", f"%{q}%", q]
    if level is not None:
        where.append("g.level = %s"); params.append(level)
    rows = db.query(f"""
        SELECT g.cpc_group, g.level, g.parent_group, g.title, t.families, t.total_ci
        FROM atlas_cpc_group g
        LEFT JOIN tech_group_stats t ON t.cpc_group = g.cpc_group AND t.cpc_subclass = g.cpc_subclass
        WHERE {' AND '.join(where)}
        ORDER BY t.families DESC NULLS LAST, g.cpc_group LIMIT %s
    """, (*params, limit))
    return {"cpc_subclass": subclass, "results": rows,
            "note": "families = patent families in the corpus whose primary CPC group is this group (NULL = none)"}


@router.get("/groups/search")
def search_groups(q: str = Query(..., min_length=3), subclasses: Optional[str] = None,
                  limit: int = Query(30, ge=1, le=200)):
    """Trigram title search across all ~254k groups; optionally restricted to comma-separated subclasses."""
    subs = [s.strip().upper() for s in (subclasses or "").split(",") if s.strip()]
    where, params = ["(g.title ILIKE %s OR word_similarity(%s, g.title) >= 0.45)"], [f"%{q}%", q]
    if subs:
        where.append("g.cpc_subclass = ANY(%s)"); params.append(subs)
    rows = db.query(f"""
        SELECT g.cpc_group, g.cpc_subclass, g.level, g.parent_group, g.title,
               word_similarity(%s, g.title) AS sim, t.families
        FROM atlas_cpc_group g
        LEFT JOIN tech_group_stats t ON t.cpc_group = g.cpc_group AND t.cpc_subclass = g.cpc_subclass
        WHERE {' AND '.join(where)}
        ORDER BY sim DESC, t.families DESC NULLS LAST LIMIT %s
    """, (q, *params, limit))
    return {"query": q, "subclasses": subs, "results": rows}


@router.get("/groups/{code:path}")
def get_group(code: str):
    code = code.strip().upper().replace(" ", "")
    g = db.query_one("SELECT * FROM atlas_cpc_group WHERE cpc_group = %s", (code,))
    if not g:
        raise HTTPException(status_code=404, detail=f"CPC group {code} not in reference table (scheme 2026.08)")
    anc = db.query("SELECT cpc_group, level, title FROM atlas_cpc_group WHERE cpc_group = ANY(%s) ORDER BY level",
                   (g["ancestors"],)) if g["ancestors"] else []
    sub = db.query_one("SELECT title FROM atlas_cpc_subclass WHERE cpc_subclass = %s", (g["cpc_subclass"],))
    children = db.query("""
        SELECT g.cpc_group, g.level, g.title, t.families FROM atlas_cpc_group g
        LEFT JOIN tech_group_stats t ON t.cpc_group = g.cpc_group
        WHERE g.parent_group = %s ORDER BY g.cpc_group LIMIT 200
    """, (code,))
    desc = db.query_one("SELECT count(*) AS n FROM atlas_cpc_group WHERE %s = ANY(ancestors)", (code,))
    stats = db.query_one("SELECT families, total_ci FROM tech_group_stats WHERE cpc_subclass = %s AND cpc_group = %s",
                         (g["cpc_subclass"], code))
    # corpus patents carrying this exact code (any position); uses idx_pc_subclass_pat via the subclass predicate.
    # Best effort: large subclasses can be slow, so cap the statement and fall back to null.
    exact = None
    try:
        db.set_statement_timeout(8000)
        exact = db.query_one("SELECT count(*) AS n FROM patent_cpc WHERE cpc_subclass = %s AND cpc_group = %s",
                             (g["cpc_subclass"], code))
    except Exception:
        exact = None
    finally:
        try:
            db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
        except Exception:
            pass
    return {
        "cpc_group": code, "cpc_subclass": g["cpc_subclass"], "subclass_title": sub["title"] if sub else None,
        "level": g["level"], "title": g["title"], "scheme_version": g["scheme_version"],
        "full_title_path": [a["title"] for a in anc] + [g["title"]],
        "ancestors": anc, "children": children, "descendant_count": int(desc["n"]),
        "families_primary": stats["families"] if stats else None,
        "patents_with_code": int(exact["n"]) if exact else None,
        "verified_by_tool": True,
    }


class ExpandRequest(BaseModel):
    cpc_groups: List[str] = Field(..., min_length=1, max_length=200)


@router.post("/groups/expand")
def expand_groups(req: ExpandRequest):
    """Return the given groups plus all their descendants (for descendant-inclusive filtering)."""
    codes = [c.strip().upper().replace(" ", "") for c in req.cpc_groups if c.strip()]
    rows = db.query("""
        SELECT cpc_group FROM atlas_cpc_group WHERE cpc_group = ANY(%s) OR ancestors && %s ORDER BY cpc_group
    """, (codes, codes))
    found = {r["cpc_group"] for r in rows}
    return {"requested": codes, "unknown": [c for c in codes if c not in found and not any(c in r["cpc_group"] for r in rows)],
            "expanded_count": len(rows), "cpc_groups": [r["cpc_group"] for r in rows]}


def expand_descendants(codes: List[str]) -> List[str]:
    """Helper used by search filters: codes + all descendants (unknown codes kept as-is)."""
    codes = [c.strip().upper().replace(" ", "") for c in codes if c and c.strip()]
    if not codes:
        return []
    rows = db.query("SELECT cpc_group FROM atlas_cpc_group WHERE cpc_group = ANY(%s) OR ancestors && %s", (codes, codes))
    out = {r["cpc_group"] for r in rows} | set(codes)
    return sorted(out)
