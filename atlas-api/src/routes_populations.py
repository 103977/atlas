"""
Populations: permanent stored search sets (spec 03_Sub_Agent_2 section 4.5, 04_Sub_Agent_3 section 4).

POST /populations                 -> run a SearchSpec and store the FULL matching set
POST /populations/setop           -> union | intersection | difference of stored sets
POST /populations/from_ids        -> store an explicit id list (e.g. second-stage INCLUDE set)
POST /populations/overlap         -> pairwise overlap + unique contribution across sets
GET  /populations?case_id=        -> list
GET  /populations/{id}            -> metadata + counts
GET  /populations/{id}/members    -> paged members (optionally only those not yet screened)
GET  /populations/{id}/sample     -> top / stratified / random sample with text
GET  /populations/{id}/owners     -> family-deduplicated entity aggregation (PAI, CI, TR, MC)
GET  /populations/{id}/families   -> family-level rows with scores
GET  /populations/{id}/cpc        -> CPC subclass / group distribution
GET  /populations/{id}/years      -> grant-year distribution
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db
import search as S
from common import new_id
from routes_search import SearchSpec, compile_spec

router = APIRouter(prefix="/populations", tags=["populations"])

LONG_STATEMENT_TIMEOUT_MS = 840_000   # population builds can exceed the 60s default


class CreatePopulationRequest(SearchSpec):
    case_id: Optional[str] = None
    query_id: Optional[str] = None
    query_version: Optional[str] = None
    label: Optional[str] = None
    created_by_execution: Optional[str] = None
    sample_limit: int = Field(20, ge=0, le=200)


class SetOpRequest(BaseModel):
    op: Literal["union", "intersection", "difference"]
    population_ids: List[str] = Field(..., min_length=1)
    case_id: Optional[str] = None
    query_id: Optional[str] = None
    query_version: Optional[str] = None
    label: Optional[str] = None
    created_by_execution: Optional[str] = None


class FromIdsRequest(BaseModel):
    patent_ids: List[str] = Field(..., min_length=1)
    case_id: Optional[str] = None
    query_id: Optional[str] = None
    query_version: Optional[str] = None
    label: Optional[str] = None
    source: Optional[str] = Field(None, description="e.g. 'second_screening_INCLUDE srv-v2'")
    created_by_execution: Optional[str] = None


class OverlapRequest(BaseModel):
    population_ids: List[str] = Field(..., min_length=2, max_length=20)


# ─────────────────────────────────────────────────────────────────────────────
def _insert_meta(pid, kind, definition, req, tsquery_text=None):
    db.execute("""
        INSERT INTO atlas_populations (population_id, case_id, query_id, query_version, label, kind,
                                       definition, tsquery_text, status, created_by_execution)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'building', %s)
    """, (pid, req.case_id, req.query_id, req.query_version, req.label, kind,
          db.jsonb(definition), tsquery_text, req.created_by_execution))


def _finalize(pid):
    db.execute("""
        UPDATE atlas_populations p SET
            member_count = (SELECT count(*) FROM atlas_population_members m WHERE m.population_id = p.population_id),
            family_count = (SELECT count(DISTINCT family_id) FROM atlas_population_members m WHERE m.population_id = p.population_id),
            status = 'complete', completed_at = now()
        WHERE population_id = %s
    """, (pid,))


def _fail(pid, err):
    try:
        db.execute("UPDATE atlas_populations SET status = 'failed', error = %s WHERE population_id = %s",
                   (str(err)[:2000], pid))
    except Exception:
        pass


def _get(pid):
    r = db.query_one("SELECT * FROM atlas_populations WHERE population_id = %s", (pid,))
    if not r:
        raise HTTPException(status_code=404, detail=f"population {pid} not found")
    for k in ("created_at", "completed_at"):
        if r.get(k):
            r[k] = r[k].isoformat()
    return r


def _sample_rows(pid, n, mode):
    base = """
        SELECT m.patent_id, m.family_id, m.rank, m.score, pf.title_abs
        FROM atlas_population_members m JOIN patent_fulltext pf ON pf.patent_id = m.patent_id
        WHERE m.population_id = %s
    """
    def run(order, limit, offset, stratum):
        rows = db.query(base + f" ORDER BY {order} LIMIT %s OFFSET %s", (pid, limit, offset))
        out = []
        for r in rows:
            title, abstract = S.split_title_abs(r["title_abs"])
            out.append({"patent_id": r["patent_id"], "family_id": r["family_id"], "rank": r["rank"],
                        "score": r["score"], "title": title, "abstract": abstract,
                        **({"stratum": stratum} if stratum else {})})
        return out
    if mode == "top":
        return run("m.rank ASC NULLS LAST", n, 0, None)
    if mode == "random":
        return run("random()", n, 0, "random")
    total = db.query_one("SELECT member_count FROM atlas_populations WHERE population_id = %s", (pid,))["member_count"]
    a = n // 3; b = n // 3; c = n - a - b
    out = run("m.rank ASC NULLS LAST", a, 0, "top")
    if total > a + c:
        out += run("m.rank ASC NULLS LAST", b, max(a, total // 2 - b // 2), "middle")
    out += run("m.rank DESC NULLS LAST", c, 0, "bottom")
    seen, dedup = set(), []
    for h in out:
        if h["patent_id"] not in seen:
            seen.add(h["patent_id"]); dedup.append(h)
    return dedup


# ─────────────────────────────────────────────────────────────────────────────
@router.post("")
def create_population(req: CreatePopulationRequest):
    tsq, fsql, fparams = compile_spec(req)
    pid = new_id("pop")
    definition = req.model_dump(exclude={"case_id", "query_id", "query_version", "label",
                                         "created_by_execution", "sample_limit"})
    _insert_meta(pid, "search", definition, req, tsq)
    try:
        db.set_statement_timeout(LONG_STATEMENT_TIMEOUT_MS)
        db.execute(f"""
            INSERT INTO atlas_population_members (population_id, patent_id, family_id, rank, score, source_query_ids)
            SELECT %s, pf.patent_id, m.family_id,
                   (row_number() OVER (ORDER BY ts_rank(pf.search_tsv, q) DESC, pf.patent_id))::int,
                   ts_rank(pf.search_tsv, q),
                   %s::text[]
            FROM patent_fulltext pf
            CROSS JOIN to_tsquery('english', %s) AS q
            LEFT JOIN patent_family_members m ON m.patent_id = pf.patent_id
            WHERE pf.search_tsv @@ q {fsql}
            ON CONFLICT (population_id, patent_id) DO NOTHING
        """, (pid, [req.query_id] if req.query_id else None, tsq, *fparams))
        _finalize(pid)
    except Exception as e:
        _fail(pid, e)
        raise HTTPException(status_code=500, detail=f"population build failed: {e}")
    finally:
        try:
            db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
        except Exception:
            pass
    meta = _get(pid)
    meta["sample"] = _sample_rows(pid, req.sample_limit, "top") if req.sample_limit else []
    meta["stored_population_complete"] = meta["status"] == "complete"
    return meta


@router.post("/setop")
def setop(req: SetOpRequest):
    ids = list(dict.fromkeys(req.population_ids))
    existing = db.query("SELECT population_id, status FROM atlas_populations WHERE population_id = ANY(%s)", (ids,))
    found = {r["population_id"]: r["status"] for r in existing}
    missing = [i for i in ids if i not in found]
    if missing:
        raise HTTPException(status_code=404, detail=f"unknown population_ids: {missing}")
    incomplete = [i for i, s in found.items() if s != "complete"]
    if incomplete:
        raise HTTPException(status_code=409, detail=f"populations not complete: {incomplete}")
    if req.op in ("intersection", "difference") and len(ids) < 2:
        raise HTTPException(status_code=400, detail=f"{req.op} needs at least 2 populations")

    pid = new_id("pop")
    _insert_meta(pid, "setop", {"op": req.op, "population_ids": ids}, req)

    agg = """
        SELECT %s AS population_id, s.patent_id, min(s.family_id) AS family_id,
               (row_number() OVER (ORDER BY min(s.rank) NULLS LAST, s.patent_id))::int AS rank,
               max(s.score) AS score,
               array_remove(array_agg(DISTINCT s.q), NULL) AS source_query_ids
        FROM (
            SELECT m.population_id, m.patent_id, m.family_id, m.rank, m.score, unnest(COALESCE(m.source_query_ids, ARRAY[NULL::text])) AS q
            FROM atlas_population_members m WHERE {where}
        ) s
        GROUP BY s.patent_id {having}
    """
    try:
        db.set_statement_timeout(LONG_STATEMENT_TIMEOUT_MS)
        if req.op == "union":
            sql = agg.format(where="m.population_id = ANY(%s)", having="")
            params = (pid, ids)
        elif req.op == "intersection":
            sql = agg.format(where="m.population_id = ANY(%s)",
                             having="HAVING count(DISTINCT s.population_id) = %s")
            params = (pid, ids, len(ids))
        else:  # difference: first minus the rest
            sql = agg.format(where="""m.population_id = %s AND NOT EXISTS (
                                  SELECT 1 FROM atlas_population_members o
                                  WHERE o.population_id = ANY(%s) AND o.patent_id = m.patent_id)""",
                             having="")
            params = (pid, ids[0], ids[1:])
        db.execute(f"""
            INSERT INTO atlas_population_members (population_id, patent_id, family_id, rank, score, source_query_ids)
            {sql}
            ON CONFLICT (population_id, patent_id) DO NOTHING
        """, params)
        _finalize(pid)
    except Exception as e:
        _fail(pid, e)
        raise HTTPException(status_code=500, detail=f"set operation failed: {e}")
    finally:
        try:
            db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
        except Exception:
            pass
    return _get(pid)


@router.post("/from_ids")
def from_ids(req: FromIdsRequest):
    ids = list(dict.fromkeys(p.strip() for p in req.patent_ids if p and p.strip()))
    pid = new_id("pop")
    _insert_meta(pid, "ids", {"source": req.source, "requested": len(ids)}, req)
    try:
        db.set_statement_timeout(LONG_STATEMENT_TIMEOUT_MS)
        db.execute("""
            INSERT INTO atlas_population_members (population_id, patent_id, family_id, rank, score, source_query_ids)
            SELECT %s, x.patent_id, m.family_id, x.ord::int, NULL, %s::text[]
            FROM unnest(%s::text[]) WITH ORDINALITY AS x(patent_id, ord)
            JOIN patent_fulltext pf ON pf.patent_id = x.patent_id
            LEFT JOIN patent_family_members m ON m.patent_id = x.patent_id
            ON CONFLICT (population_id, patent_id) DO NOTHING
        """, (pid, [req.query_id] if req.query_id else None, ids))
        _finalize(pid)
    except Exception as e:
        _fail(pid, e)
        raise HTTPException(status_code=500, detail=f"from_ids failed: {e}")
    finally:
        try:
            db.set_statement_timeout(db.DEFAULT_STATEMENT_TIMEOUT_MS)
        except Exception:
            pass
    meta = _get(pid)
    stored = {r["patent_id"] for r in db.query(
        "SELECT patent_id FROM atlas_population_members WHERE population_id = %s", (pid,))}
    meta["not_found"] = [p for p in ids if p not in stored]
    return meta


@router.post("/overlap")
def overlap(req: OverlapRequest):
    ids = list(dict.fromkeys(req.population_ids))
    sizes = {r["population_id"]: r["member_count"] for r in db.query(
        "SELECT population_id, member_count FROM atlas_populations WHERE population_id = ANY(%s)", (ids,))}
    missing = [i for i in ids if i not in sizes]
    if missing:
        raise HTTPException(status_code=404, detail=f"unknown population_ids: {missing}")
    pairs = db.query("""
        SELECT a.population_id AS a, b.population_id AS b, count(*) AS shared
        FROM atlas_population_members a
        JOIN atlas_population_members b ON b.patent_id = a.patent_id AND b.population_id > a.population_id
        WHERE a.population_id = ANY(%s) AND b.population_id = ANY(%s)
        GROUP BY a.population_id, b.population_id
    """, (ids, ids))
    uniq = db.query("""
        SELECT population_id, count(*) AS unique_members FROM (
            SELECT patent_id, min(population_id) AS population_id
            FROM atlas_population_members WHERE population_id = ANY(%s)
            GROUP BY patent_id HAVING count(*) = 1
        ) u GROUP BY population_id
    """, (ids,))
    union_n = db.query_one("""
        SELECT count(DISTINCT patent_id) AS n FROM atlas_population_members WHERE population_id = ANY(%s)
    """, (ids,))["n"]
    uniq_map = {r["population_id"]: r["unique_members"] for r in uniq}
    return {
        "population_ids": ids,
        "union_size": int(union_n),
        "per_population": [{"population_id": i, "members": sizes[i],
                            "unique_members": int(uniq_map.get(i, 0)),
                            "unique_share": round(uniq_map.get(i, 0) / sizes[i], 4) if sizes[i] else None} for i in ids],
        "pairwise": [{"a": p["a"], "b": p["b"], "shared": int(p["shared"]),
                      "jaccard": round(p["shared"] / (sizes[p["a"]] + sizes[p["b"]] - p["shared"]), 4)
                      if (sizes[p["a"]] + sizes[p["b"]] - p["shared"]) else None} for p in pairs],
    }


@router.get("")
def list_populations(case_id: Optional[str] = None, limit: int = Query(100, ge=1, le=500)):
    if case_id:
        rows = db.query("""SELECT population_id, case_id, query_id, query_version, label, kind, member_count,
                                  family_count, status, created_at FROM atlas_populations
                           WHERE case_id = %s ORDER BY created_at DESC LIMIT %s""", (case_id, limit))
    else:
        rows = db.query("""SELECT population_id, case_id, query_id, query_version, label, kind, member_count,
                                  family_count, status, created_at FROM atlas_populations
                           ORDER BY created_at DESC LIMIT %s""", (limit,))
    for r in rows:
        r["created_at"] = r["created_at"].isoformat()
    return {"results": rows}


@router.get("/{pid}")
def get_population(pid: str):
    meta = _get(pid)
    meta["query_contributions"] = db.query("""
        SELECT q AS query_id, count(*) AS members FROM (
            SELECT unnest(source_query_ids) AS q FROM atlas_population_members WHERE population_id = %s
        ) s GROUP BY q ORDER BY members DESC
    """, (pid,))
    return meta


@router.get("/{pid}/members")
def members(pid: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000),
            with_text: bool = False, include_claims: bool = False,
            case_id: Optional[str] = None, unscreened_in_version: Optional[str] = None,
            order: Literal["rank", "patent_id"] = "rank"):
    _get(pid)
    where, params = ["m.population_id = %s"], [pid]
    if unscreened_in_version:
        if not case_id:
            raise HTTPException(status_code=400, detail="case_id required with unscreened_in_version")
        # UNPROCESSED / FAILED rows count as still pending so a resumed run picks them up again
        where.append("""NOT EXISTS (SELECT 1 FROM atlas_screening_results s
                        WHERE s.case_id = %s AND s.screening_result_version = %s AND s.patent_id = m.patent_id
                          AND s.decision NOT IN ('UNPROCESSED', 'FAILED'))""")
        params += [case_id, unscreened_in_version]
    order_sql = "m.rank ASC NULLS LAST, m.patent_id" if order == "rank" else "m.patent_id"
    text_cols = ", pf.title_abs" + (", pf.claims" if include_claims else "") if with_text else ""
    text_join = "JOIN patent_fulltext pf ON pf.patent_id = m.patent_id" if with_text else ""
    rows = db.query(f"""
        SELECT m.patent_id, m.family_id, m.rank, m.score, m.source_query_ids{text_cols}
        FROM atlas_population_members m {text_join}
        WHERE {' AND '.join(where)} ORDER BY {order_sql} LIMIT %s OFFSET %s
    """, (*params, limit, offset))
    total = db.query_one(f"SELECT count(*) AS n FROM atlas_population_members m WHERE {' AND '.join(where)}", tuple(params))["n"]
    out = []
    for r in rows:
        item = {k: r[k] for k in ("patent_id", "family_id", "rank", "score", "source_query_ids")}
        if with_text:
            item["title"], item["abstract"] = S.split_title_abs(r["title_abs"])
            if include_claims:
                item["claims"] = r.get("claims")
        out.append(item)
    return {"population_id": pid, "total": int(total), "offset": offset, "returned": len(out), "results": out}


@router.get("/{pid}/sample")
def sample(pid: str, n: int = Query(100, ge=1, le=300),
           mode: Literal["top", "stratified", "random"] = "stratified"):
    _get(pid)
    return {"population_id": pid, "mode": mode, "results": _sample_rows(pid, n, mode)}


@router.get("/{pid}/owners")
def owners(pid: str, limit: int = Query(50, ge=1, le=500), min_families: int = Query(1, ge=1),
           active_only: bool = True, include_unassigned: bool = False):
    _get(pid)
    status_sql = "AND fo.family_status = 'active' AND COALESCE(fs.is_active, 1) = 1" if active_only else ""
    unassigned_sql = "" if include_unassigned else "AND fo.canonical_parent_key <> 'unassigned'"
    rows = db.query(f"""
        WITH fam AS (
            SELECT family_id, count(*) AS patents_in_population, min(rank) AS best_rank
            FROM atlas_population_members WHERE population_id = %s AND family_id IS NOT NULL GROUP BY family_id
        )
        SELECT fo.canonical_parent_key,
               max(fo.family_owner_ultimate_parent) AS ultimate_parent,
               count(*) AS families,
               sum(fam.patents_in_population) AS patents,
               round(sum(fs.competitive_impact)::numeric, 3) AS pai_in_population,
               round(avg(fs.competitive_impact)::numeric, 4) AS avg_ci,
               round(avg(fs.technology_relevance)::numeric, 4) AS avg_tr,
               round(avg(fs.market_coverage)::numeric, 4) AS avg_mc,
               round(max(fs.competitive_impact)::numeric, 4) AS max_ci,
               count(*) FILTER (WHERE fs.competitive_impact IS NULL) AS families_without_score
        FROM fam
        JOIN family_ownership fo ON fo.family_id = fam.family_id
        LEFT JOIN family_scores fs ON fs.family_id = fam.family_id
        WHERE TRUE {status_sql} {unassigned_sql}
        GROUP BY fo.canonical_parent_key
        HAVING count(*) >= %s
        ORDER BY pai_in_population DESC NULLS LAST, families DESC
        LIMIT %s
    """, (pid, min_families, limit))
    totals = db.query_one(f"""
        WITH fam AS (SELECT DISTINCT family_id FROM atlas_population_members WHERE population_id = %s AND family_id IS NOT NULL)
        SELECT count(*) AS families_total,
               count(*) FILTER (WHERE fo.family_id IS NULL) AS families_without_ownership,
               count(*) FILTER (WHERE fo.canonical_parent_key = 'unassigned') AS families_unassigned,
               count(*) FILTER (WHERE fo.family_status = 'active') AS families_active
        FROM fam LEFT JOIN family_ownership fo ON fo.family_id = fam.family_id
    """, (pid,))
    return {
        "population_id": pid,
        "metric_note": "pai_in_population = sum of family CI within this population only; label as Company Strength within the selected population",
        "active_only": active_only,
        "totals": totals,
        "results": rows,
    }


@router.get("/{pid}/families")
def families(pid: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000),
             order: Literal["ci", "rank", "year"] = "ci"):
    _get(pid)
    order_sql = {"ci": "fs.competitive_impact DESC NULLS LAST",
                 "rank": "fam.best_rank ASC NULLS LAST",
                 "year": "f.grant_year DESC NULLS LAST"}[order]
    rows = db.query(f"""
        WITH fam AS (
            SELECT family_id, count(*) AS patents_in_population, min(rank) AS best_rank,
                   array_agg(patent_id ORDER BY rank) AS patent_ids
            FROM atlas_population_members WHERE population_id = %s AND family_id IS NOT NULL GROUP BY family_id
        )
        SELECT fam.family_id, fam.patents_in_population, fam.best_rank, fam.patent_ids,
               f.root_patent_id, f.grant_year, f.member_count, f.earliest_patent_date,
               fo.canonical_parent_key, fo.family_status,
               fs.competitive_impact, fs.technology_relevance, fs.market_coverage, fs.is_active,
               mc.years_remaining, fc.forward_citation_count
        FROM fam
        LEFT JOIN families f ON f.family_id = fam.family_id
        LEFT JOIN family_ownership fo ON fo.family_id = fam.family_id
        LEFT JOIN family_scores fs ON fs.family_id = fam.family_id
        LEFT JOIN market_coverage mc ON mc.family_id = fam.family_id
        LEFT JOIN family_citations fc ON fc.family_id = fam.family_id
        ORDER BY {order_sql}, fam.family_id
        LIMIT %s OFFSET %s
    """, (pid, limit, offset))
    return {"population_id": pid, "offset": offset, "returned": len(rows), "results": rows}


@router.get("/{pid}/cpc")
def cpc_breakdown(pid: str, level: Literal["subclass", "group"] = "subclass",
                  subclass: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    _get(pid)
    if level == "subclass":
        rows = db.query("""
            SELECT pc.cpc_subclass, t.title, count(DISTINCT pc.patent_id) AS patents,
                   count(DISTINCT m.family_id) AS families
            FROM atlas_population_members m
            JOIN patent_cpc pc ON pc.patent_id = m.patent_id
            LEFT JOIN atlas_cpc_subclass t ON t.cpc_subclass = pc.cpc_subclass
            WHERE m.population_id = %s
            GROUP BY pc.cpc_subclass, t.title ORDER BY patents DESC LIMIT %s
        """, (pid, limit))
    else:
        where, params = ["m.population_id = %s"], [pid]
        if subclass:
            where.append("pc.cpc_subclass = %s"); params.append(subclass.upper())
        rows = db.query(f"""
            SELECT pc.cpc_subclass, pc.cpc_group, count(DISTINCT pc.patent_id) AS patents,
                   count(DISTINCT m.family_id) AS families
            FROM atlas_population_members m JOIN patent_cpc pc ON pc.patent_id = m.patent_id
            WHERE {' AND '.join(where)}
            GROUP BY pc.cpc_subclass, pc.cpc_group ORDER BY patents DESC LIMIT %s
        """, (*params, limit))
    return {"population_id": pid, "level": level, "note": "a patent with several CPC codes is counted under each", "results": rows}


@router.get("/{pid}/years")
def years(pid: str):
    _get(pid)
    rows = db.query("""
        SELECT f.grant_year, count(DISTINCT m.patent_id) AS patents, count(DISTINCT m.family_id) AS families
        FROM atlas_population_members m
        LEFT JOIN families f ON f.family_id = m.family_id
        WHERE m.population_id = %s GROUP BY f.grant_year ORDER BY f.grant_year
    """, (pid,))
    return {"population_id": pid, "date_basis": "family grant_year (families.grant_year)", "results": rows}
