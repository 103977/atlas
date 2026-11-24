"""
Preliminary (non-storing) search endpoints for Sub_Agent_2.

POST /search/preview  -> ranked / stratified / random sample with matched-field info
POST /search/count    -> total hits plus per-term and per-group contribution counts
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import db
import search as S

router = APIRouter(prefix="/search", tags=["search"])

MAX_TERMS_FOR_MATCH_INFO = 40


class SearchSpec(BaseModel):
    groups: List[List[str]] = Field(..., description="AND of OR-groups. Each inner list is OR'd; groups are AND'd.")
    exclude: List[str] = Field(default_factory=list, description="NOT terms. Last resort per spec.")
    fields: List[Literal["title_abstract", "claims"]] = Field(default_factory=lambda: ["title_abstract", "claims"])
    cpc_subclasses: List[str] = Field(default_factory=list)
    cpc_groups: List[str] = Field(default_factory=list)
    include_cpc_descendants: bool = Field(True, description="expand cpc_groups to all descendant groups (CPC hierarchy)")
    grant_year_from: Optional[int] = None
    grant_year_to: Optional[int] = None
    legal_status: List[str] = Field(default_factory=list, description="active | lapsed | expired")
    owner_keys: List[str] = Field(default_factory=list, description="canonical_parent_key values")
    within_population_id: Optional[str] = None


class PreviewRequest(SearchSpec):
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0)
    sample_mode: Literal["top", "stratified", "random"] = "top"
    include_claims: bool = False
    claims_chars: int = Field(0, ge=0, le=20000, description="0 = full claims when include_claims")


class CountRequest(SearchSpec):
    per_term_counts: bool = True
    per_group_counts: bool = True


def validate_tsquery(tsq: str) -> str:
    """
    Parse the tsquery on the server before touching the corpus. An empty query (all stop
    words) would bypass the GIN index and scan 3.7M rows until the statement timeout, so it
    is rejected here with a 400. Returns the normalised tsquery text Postgres will run.
    """
    try:
        row = db.query_one(
            "SELECT numnode(to_tsquery('english', %s)) AS n, to_tsquery('english', %s)::text AS q", (tsq, tsq))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"invalid search expression: {str(e).splitlines()[0]}")
    if not row or int(row["n"]) == 0:
        raise HTTPException(status_code=400, detail="search expression contains only stop words or no indexable terms")
    return row["q"]


def compile_spec(spec: SearchSpec):
    try:
        tsq = S.spec_to_tsquery(spec.groups, spec.exclude, spec.fields)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    validate_tsquery(tsq)
    groups = spec.cpc_groups
    if groups and spec.include_cpc_descendants:
        from routes_cpc import expand_descendants
        groups = expand_descendants(groups)
    fsql, fparams = S.build_filters(
        cpc_subclasses=spec.cpc_subclasses, cpc_groups=groups,
        grant_year_from=spec.grant_year_from, grant_year_to=spec.grant_year_to,
        legal_status=spec.legal_status, owner_keys=spec.owner_keys,
        within_population_id=spec.within_population_id,
    )
    return tsq, fsql, fparams


def _row_to_hit(r, terms, include_claims, claims_chars, stratum=None):
    title, abstract = S.split_title_abs(r.get("title_abs"))
    matched = r.get("matched_terms") or []
    hit = {
        "patent_id": r["patent_id"],
        "family_id": r.get("family_id"),
        "title": title,
        "abstract": abstract,
        "score": float(r["score"]) if r.get("score") is not None else None,
        "matched_title_abstract": bool(r.get("m_ta")),
        "matched_claims": bool(r.get("m_cl")),
        "matched_terms": [t for t, ok in zip(terms, matched) if ok],
    }
    if stratum:
        hit["stratum"] = stratum
    if include_claims:
        c = r.get("claims") or ""
        hit["claims"] = c[:claims_chars] if claims_chars else c
        hit["claims_truncated"] = bool(claims_chars and len(c) > claims_chars)
    return hit


def _sample_sql(fsql, terms, include_claims, order_sql):
    """Build the sample SELECT text. Param order: ta_q, cl_q, *term_qs, tsq, *fparams, limit, offset."""
    term_checks = ", ".join(["(pf.search_tsv @@ to_tsquery('english', %s))"] * len(terms))
    claims_col = ", pf.claims" if include_claims else ""
    sql = f"""
        SELECT pf.patent_id, m.family_id, pf.title_abs{claims_col},
               ts_rank(pf.search_tsv, q) AS score,
               (pf.search_tsv @@ to_tsquery('english', %s)) AS m_ta,
               (pf.search_tsv @@ to_tsquery('english', %s)) AS m_cl,
               ARRAY[{term_checks}]::boolean[] AS matched_terms
        FROM patent_fulltext pf
        CROSS JOIN to_tsquery('english', %s) AS q
        LEFT JOIN patent_family_members m ON m.patent_id = pf.patent_id
        WHERE pf.search_tsv @@ q {fsql}
        ORDER BY {order_sql}
        LIMIT %s OFFSET %s
    """
    return sql


def _field_variants(spec: SearchSpec):
    """tsquery restricted to title/abstract only and to claims only (for matched-field flags)."""
    ta = S.spec_to_tsquery(spec.groups, spec.exclude, ["title_abstract"])
    cl = S.spec_to_tsquery(spec.groups, spec.exclude, ["claims"])
    return ta, cl


@router.post("/preview")
def preview(req: PreviewRequest):
    tsq, fsql, fparams = compile_spec(req)
    ta_q, cl_q = _field_variants(req)
    terms = S.flatten_terms(req.groups)[:MAX_TERMS_FOR_MATCH_INFO]
    term_qs = [S.term_to_tsquery(t, req.fields) or "zzzznomatch" for t in terms]

    try:
        total = db.query_one(
            f"SELECT count(*) AS n FROM patent_fulltext pf WHERE pf.search_tsv @@ to_tsquery('english', %s) {fsql}",
            (tsq, *fparams),
        )["n"]
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"search failed: {e}")

    def run(order_sql, limit, offset, stratum):
        sql = _sample_sql(fsql, terms, req.include_claims, order_sql)
        params = (ta_q, cl_q, *term_qs, tsq, *fparams, limit, offset)
        rows = db.query(sql, params)
        return [_row_to_hit(r, terms, req.include_claims, req.claims_chars, stratum) for r in rows]

    results = []
    try:
        if req.sample_mode == "top":
            results = run("score DESC, pf.patent_id", req.limit, req.offset, None)
        elif req.sample_mode == "random":
            results = run("random()", req.limit, 0, "random")
        else:  # stratified: top third, middle third, bottom third of the ranked list
            a = req.limit // 3
            b = req.limit // 3
            c = req.limit - a - b
            results += run("score DESC, pf.patent_id", a, 0, "top")
            if total > a + c:
                mid_off = max(a, int(total) // 2 - b // 2)
                results += run("score DESC, pf.patent_id", b, mid_off, "middle")
            results += run("score ASC, pf.patent_id", c, 0, "bottom")
            seen, dedup = set(), []
            for h in results:
                if h["patent_id"] not in seen:
                    seen.add(h["patent_id"])
                    dedup.append(h)
            results = dedup
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"sample failed: {e}")

    return {
        "tsquery": tsq,
        "fields": req.fields,
        "total_hits": int(total),
        "returned": len(results),
        "sample_mode": req.sample_mode,
        "offset": req.offset,
        "retrieval_bias": "rank-ordered top sample" if req.sample_mode == "top" else req.sample_mode,
        "results": results,
    }


@router.post("/count")
def count(req: CountRequest):
    tsq, fsql, fparams = compile_spec(req)
    cols = ["count(*) AS total"]
    params: list = []
    term_list, group_list = [], []

    if req.per_term_counts:
        for t in S.flatten_terms(req.groups)[:MAX_TERMS_FOR_MATCH_INFO]:
            tq = S.term_to_tsquery(t, req.fields)
            if tq:
                term_list.append(t)
                cols.append(f"count(*) FILTER (WHERE pf.search_tsv @@ to_tsquery('english', %s)) AS t{len(term_list)}")
                params.append(tq)
    if req.per_group_counts and len(req.groups) > 1:
        for i, g in enumerate(req.groups):
            gq = S.group_to_tsquery(g, req.fields)
            if gq:
                group_list.append(i)
                cols.append(f"count(*) FILTER (WHERE pf.search_tsv @@ to_tsquery('english', %s)) AS g{i}")
                params.append(gq)

    # Scan the OR-union of all terms once so per-term counts are measured on the same
    # filtered corpus. The AND'd total is computed in the same pass via FILTER.
    union_q = S.spec_to_tsquery([S.flatten_terms(req.groups)], None, req.fields)
    validate_tsquery(union_q)
    cols[0] = "count(*) FILTER (WHERE pf.search_tsv @@ to_tsquery('english', %s)) AS total"
    params.insert(0, tsq)
    sql = f"SELECT {', '.join(cols)} FROM patent_fulltext pf WHERE pf.search_tsv @@ to_tsquery('english', %s) {fsql}"
    params.append(union_q)
    params.extend(fparams)
    try:
        row = db.query_one(sql, tuple(params))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"count failed: {e}")

    values = list(row.values())
    out = {"tsquery": tsq, "total_hits": int(values[0])}
    idx = 1
    if term_list:
        out["per_term"] = {t: int(values[idx + i]) for i, t in enumerate(term_list)}
        idx += len(term_list)
    if group_list:
        out["per_group"] = {f"group_{i}": int(values[idx + j]) for j, i in enumerate(group_list)}
    return out
