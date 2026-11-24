"""
Patent record retrieval for screening (Sub_Agent_3) and reading (Sub_Agent_4).

POST /patents/text          -> title/abstract (+claims) for up to 200 ids, with family_id and CPC
GET  /patents/text          -> same, comma-separated ids (max 50)
GET  /patents/{patent_id}   -> full record: text, family, scores, legal status, ownership, CPC
"""
from typing import List

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db
import search as S
from common import split_csv

router = APIRouter(prefix="/patents", tags=["patents"])


class TextRequest(BaseModel):
    patent_ids: List[str] = Field(..., min_length=1, max_length=200)
    include_claims: bool = False
    claims_chars: int = Field(0, ge=0, le=50000, description="0 = full claims")


def _fetch_text(ids: List[str], include_claims: bool, claims_chars: int):
    ids = [i.strip() for i in ids if i and i.strip()]
    claims_col = ", pf.claims" if include_claims else ""
    rows = db.query(f"""
        SELECT pf.patent_id, pf.title_abs{claims_col},
               m.family_id, f.grant_year, fo.canonical_parent_key, ls.status AS legal_status,
               (SELECT array_agg(DISTINCT pc.cpc_subclass ORDER BY pc.cpc_subclass)
                  FROM patent_cpc pc WHERE pc.patent_id = pf.patent_id) AS cpc_subclasses
        FROM patent_fulltext pf
        LEFT JOIN patent_family_members m ON m.patent_id = pf.patent_id
        LEFT JOIN families f ON f.family_id = m.family_id
        LEFT JOIN family_ownership fo ON fo.family_id = m.family_id
        LEFT JOIN legal_status ls ON ls.patent_id = pf.patent_id
        WHERE pf.patent_id = ANY(%s)
    """, (ids,))
    by_id = {r["patent_id"]: r for r in rows}
    results = []
    for pid in ids:
        r = by_id.get(pid)
        if not r:
            continue
        title, abstract = S.split_title_abs(r["title_abs"])
        item = {
            "patent_id": pid, "family_id": r["family_id"], "grant_year": r["grant_year"],
            "owner_key": r["canonical_parent_key"], "legal_status": r["legal_status"],
            "cpc_subclasses": r["cpc_subclasses"] or [],
            "title": title, "abstract": abstract,
            "fields_available": ["title", "abstract", "claims"],
        }
        if include_claims:
            c = r.get("claims") or ""
            item["claims"] = c[:claims_chars] if claims_chars else c
            item["claims_truncated"] = bool(claims_chars and len(c) > claims_chars)
            item["claims_chars_total"] = len(c)
        results.append(item)
    found = {r["patent_id"] for r in results}
    return {"requested": len(ids), "found": len(results), "results": results,
            "not_found": [p for p in ids if p not in found]}


@router.post("/text")
def patents_text_post(req: TextRequest):
    return _fetch_text(req.patent_ids, req.include_claims, req.claims_chars)


@router.get("/text")
def patents_text_get(patent_ids: str = Query(...), include_claims: bool = False,
                     claims_chars: int = Query(0, ge=0, le=50000)):
    ids = split_csv(patent_ids)
    if not ids:
        raise HTTPException(status_code=400, detail="patent_ids required")
    if len(ids) > 50:
        raise HTTPException(status_code=400, detail="max 50 ids on GET; use POST /patents/text for up to 200")
    return _fetch_text(ids, include_claims, claims_chars)


@router.get("/{patent_id}")
def patent_detail(patent_id: str):
    pid = patent_id.strip()
    r = db.query_one("""
        SELECT pf.patent_id, pf.title_abs, pf.claims, m.family_id,
               f.root_patent_id, f.earliest_patent_date, f.grant_year, f.member_count,
               fo.canonical_parent_key, fo.family_owner_ultimate_parent, fo.family_status,
               fs.competitive_impact, fs.technology_relevance, fs.market_coverage, fs.is_active,
               mc.years_remaining,
               ls.status AS legal_status, ls.expiry_date, ls.fee_lapsed, ls.term_expired, ls.terminal_disclaimer,
               po.grant_owner_entity_id, po.current_owner_entity_id, po.num_transfers, po.last_transfer_date,
               fc.forward_citation_count, fc.backward_citation_count, fc.self_citation_count
        FROM patent_fulltext pf
        LEFT JOIN patent_family_members m ON m.patent_id = pf.patent_id
        LEFT JOIN families f ON f.family_id = m.family_id
        LEFT JOIN family_ownership fo ON fo.family_id = m.family_id
        LEFT JOIN family_scores fs ON fs.family_id = m.family_id
        LEFT JOIN market_coverage mc ON mc.family_id = m.family_id
        LEFT JOIN legal_status ls ON ls.patent_id = pf.patent_id
        LEFT JOIN patent_ownership po ON po.patent_id = pf.patent_id
        LEFT JOIN family_citations fc ON fc.family_id = m.family_id
        WHERE pf.patent_id = %s
    """, (pid,))
    if not r:
        raise HTTPException(status_code=404, detail=f"patent {pid} not found")
    cpc = db.query("""
        SELECT cpc_section, cpc_class, cpc_subclass, cpc_group, cpc_sequence
        FROM patent_cpc WHERE patent_id = %s ORDER BY cpc_sequence
    """, (pid,))
    members = db.query("""
        SELECT pfm.patent_id, ls.status FROM patent_family_members pfm
        LEFT JOIN legal_status ls ON ls.patent_id = pfm.patent_id
        WHERE pfm.family_id = %s ORDER BY pfm.patent_id
    """, (r["family_id"],)) if r["family_id"] else []
    title, abstract = S.split_title_abs(r["title_abs"])
    return {
        "patent_id": pid, "title": title, "abstract": abstract, "claims": r["claims"],
        "family": {
            "family_id": r["family_id"], "root_patent_id": r["root_patent_id"],
            "earliest_patent_date": r["earliest_patent_date"], "grant_year": r["grant_year"],
            "member_count": r["member_count"], "family_status": r["family_status"],
            "members": members,
        },
        "ownership": {
            "canonical_parent_key": r["canonical_parent_key"],
            "ultimate_parent": r["family_owner_ultimate_parent"],
            "grant_owner_entity_id": r["grant_owner_entity_id"],
            "current_owner_entity_id": r["current_owner_entity_id"],
            "num_transfers": r["num_transfers"], "last_transfer_date": r["last_transfer_date"],
        },
        "scores": {
            "competitive_impact": r["competitive_impact"], "technology_relevance": r["technology_relevance"],
            "market_coverage": r["market_coverage"], "is_active": r["is_active"],
            "years_remaining": r["years_remaining"],
            "forward_citation_count": r["forward_citation_count"],
            "backward_citation_count": r["backward_citation_count"],
            "self_citation_count": r["self_citation_count"],
            "score_unit": "family",
        },
        "legal": {
            "status": r["legal_status"], "expiry_date": r["expiry_date"], "fee_lapsed": r["fee_lapsed"],
            "term_expired": r["term_expired"], "terminal_disclaimer": r["terminal_disclaimer"],
        },
        "cpc": cpc,
        "fields_available": ["title", "abstract", "claims"],
        "fields_not_available": ["description", "figures", "examples"],
    }
