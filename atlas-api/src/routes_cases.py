"""
Case workflow state for the Main Agent (01_Main_Agent) and Appendix C storage.

Cases, versions, approvals, executions, artifacts, screening / classification / reading
results, metric results, external facts. Everything is insert / upsert; nothing is deleted.
"""
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

import db
from common import new_id

router = APIRouter(prefix="/cases", tags=["cases"])

# spec field names model_profile / model_id collide with pydantic's reserved "model_" prefix
_ALLOW_MODEL_PREFIX = ConfigDict(protected_namespaces=())

STAGES = ["R1", "R2", "R3", "R4A", "R4B", "R5", "R6", "R7", "R8", "R9", "R10", "R11", "R12", "R13", "DONE"]
VERSION_TYPES = {
    "scope_version", "external_discovery_version", "search_strategy_version", "query_version",
    "screening_criteria_version", "taxonomy_version", "screening_result_version",
    "reading_policy_version", "reading_result_version", "company_normalization_version",
    "score_version", "analysis_selection_version", "analysis_version", "prompt_version",
}
DECISIONS = {"INCLUDE", "EXCLUDE", "HOLD", "UNPROCESSED", "FAILED"}


def _iso(row: Dict[str, Any]):
    for k, v in list(row.items()):
        if hasattr(v, "isoformat"):
            row[k] = v.isoformat()
    return row


def _case_exists(case_id: str):
    if not db.query_one("SELECT 1 FROM atlas_cases WHERE case_id = %s", (case_id,)):
        raise HTTPException(status_code=404, detail=f"case {case_id} not found")


def _dedupe(items, key):
    """Keep the last item per key so one batch never hits the same conflict target twice."""
    out = {}
    for it in items:
        out[key(it)] = it
    return list(out.values())


# ── cases ────────────────────────────────────────────────────────────────────
class CaseCreate(BaseModel):
    case_id: Optional[str] = None
    workflow_id: Optional[str] = None
    user_id: Optional[str] = None
    title: Optional[str] = None
    objective: Optional[str] = None
    language: Optional[str] = None
    state: Dict[str, Any] = Field(default_factory=dict)


class CasePatch(BaseModel):
    title: Optional[str] = None
    objective: Optional[str] = None
    language: Optional[str] = None
    current_stage: Optional[str] = None
    status: Optional[str] = None
    state: Optional[Dict[str, Any]] = Field(None, description="replaces the whole state object")
    state_merge: Optional[Dict[str, Any]] = Field(None, description="shallow-merged into state (jsonb ||)")


@router.post("")
def create_case(req: CaseCreate):
    cid = req.case_id or new_id("case")
    db.execute("""
        INSERT INTO atlas_cases (case_id, workflow_id, user_id, title, objective, language, state)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, (cid, req.workflow_id or cid, req.user_id, req.title, req.objective, req.language, db.jsonb(req.state)))
    return get_case(cid)


@router.get("")
def list_cases(user_id: Optional[str] = None, status: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    where, params = ["TRUE"], []
    if user_id:
        where.append("user_id = %s"); params.append(user_id)
    if status:
        where.append("status = %s"); params.append(status)
    rows = db.query(f"""SELECT case_id, workflow_id, user_id, title, current_stage, status, created_at, updated_at
                        FROM atlas_cases WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT %s""",
                    (*params, limit))
    return {"results": [_iso(r) for r in rows]}


@router.get("/{case_id}")
def get_case(case_id: str):
    r = db.query_one("SELECT * FROM atlas_cases WHERE case_id = %s", (case_id,))
    if not r:
        raise HTTPException(status_code=404, detail=f"case {case_id} not found")
    return _iso(r)


@router.patch("/{case_id}")
def patch_case(case_id: str, req: CasePatch):
    _case_exists(case_id)
    if req.current_stage and req.current_stage not in STAGES:
        raise HTTPException(status_code=400, detail=f"current_stage must be one of {STAGES}")
    sets, params = ["updated_at = now()"], []
    for f in ("title", "objective", "language", "current_stage", "status"):
        v = getattr(req, f)
        if v is not None:
            sets.append(f"{f} = %s"); params.append(v)
    if req.state is not None:
        sets.append("state = %s"); params.append(db.jsonb(req.state))
    elif req.state_merge is not None:
        sets.append("state = state || %s::jsonb"); params.append(db.jsonb(req.state_merge))
    db.execute(f"UPDATE atlas_cases SET {', '.join(sets)} WHERE case_id = %s", (*params, case_id))
    return get_case(case_id)


@router.get("/{case_id}/summary")
def case_summary(case_id: str):
    """Turn-start review bundle (01_Main_Agent section 4)."""
    case = get_case(case_id)
    approved = db.query("""SELECT version_type, version_id, approved_at FROM atlas_versions
                           WHERE case_id = %s AND status = 'approved'""", (case_id,))
    pending = db.query("""SELECT version_type, version_id, created_at FROM atlas_versions
                          WHERE case_id = %s AND status = 'proposed' ORDER BY created_at""", (case_id,))
    approvals = db.query("""SELECT approval_id, stage, decision, user_text, created_at FROM atlas_approvals
                            WHERE case_id = %s ORDER BY created_at DESC LIMIT 20""", (case_id,))
    pops = db.query("""SELECT population_id, query_id, query_version, label, kind, member_count, family_count, status
                       FROM atlas_populations WHERE case_id = %s ORDER BY created_at""", (case_id,))
    screening = db.query("""SELECT screening_result_version, decision, count(*) AS n
                            FROM atlas_screening_results WHERE case_id = %s
                            GROUP BY 1, 2 ORDER BY 1, 2""", (case_id,))
    artifacts = db.query("""SELECT artifact_id, artifact_type, label, stage, created_at FROM atlas_artifacts
                            WHERE case_id = %s ORDER BY created_at DESC LIMIT 50""", (case_id,))
    usage = db.query_one("""SELECT count(*) AS executions, coalesce(sum(total_tokens),0) AS total_tokens,
                                   coalesce(sum(estimated_cost),0) AS estimated_cost,
                                   count(*) FILTER (WHERE status = 'failed') AS failed
                            FROM atlas_executions WHERE case_id = %s""", (case_id,))
    return {
        "case": case,
        "approved_versions": {r["version_type"]: r["version_id"] for r in approved},
        "pending_versions": [_iso(r) for r in pending],
        "recent_approvals": [_iso(r) for r in approvals],
        "populations": pops,
        "screening_counts": screening,
        "artifacts": [_iso(r) for r in artifacts],
        "usage": usage,
    }


# ── versions ─────────────────────────────────────────────────────────────────
class VersionCreate(BaseModel):
    version_type: str
    version_id: str
    parent_version_id: Optional[str] = None
    content: Dict[str, Any] = Field(default_factory=dict)
    status: str = "proposed"
    created_by_execution: Optional[str] = None


class VersionApprove(BaseModel):
    approved_by: Optional[str] = None
    supersede_previous: bool = True


@router.post("/{case_id}/versions")
def create_version(case_id: str, req: VersionCreate):
    _case_exists(case_id)
    if req.version_type not in VERSION_TYPES:
        raise HTTPException(status_code=400, detail=f"version_type must be one of {sorted(VERSION_TYPES)}")
    db.execute("""
        INSERT INTO atlas_versions (case_id, version_type, version_id, parent_version_id, status, content, created_by_execution)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (case_id, version_type, version_id) DO UPDATE
            SET content = EXCLUDED.content, parent_version_id = EXCLUDED.parent_version_id
            WHERE atlas_versions.status = 'proposed'
    """, (case_id, req.version_type, req.version_id, req.parent_version_id, req.status,
          db.jsonb(req.content), req.created_by_execution))
    return get_version(case_id, req.version_type, req.version_id)


@router.get("/{case_id}/versions")
def list_versions(case_id: str, version_type: Optional[str] = None, status: Optional[str] = None,
                  include_content: bool = False):
    where, params = ["case_id = %s"], [case_id]
    if version_type:
        where.append("version_type = %s"); params.append(version_type)
    if status:
        where.append("status = %s"); params.append(status)
    cols = "*" if include_content else "case_id, version_type, version_id, parent_version_id, status, approved_by, approved_at, created_at"
    rows = db.query(f"SELECT {cols} FROM atlas_versions WHERE {' AND '.join(where)} ORDER BY version_type, created_at", tuple(params))
    return {"results": [_iso(r) for r in rows]}


@router.get("/{case_id}/versions/{version_type}/{version_id}")
def get_version(case_id: str, version_type: str, version_id: str):
    r = db.query_one("SELECT * FROM atlas_versions WHERE case_id = %s AND version_type = %s AND version_id = %s",
                     (case_id, version_type, version_id))
    if not r:
        raise HTTPException(status_code=404, detail="version not found")
    return _iso(r)


@router.post("/{case_id}/versions/{version_type}/{version_id}/approve")
def approve_version(case_id: str, version_type: str, version_id: str, req: VersionApprove):
    get_version(case_id, version_type, version_id)
    if req.supersede_previous:
        db.execute("""UPDATE atlas_versions SET status = 'superseded'
                      WHERE case_id = %s AND version_type = %s AND status = 'approved' AND version_id <> %s""",
                   (case_id, version_type, version_id))
    db.execute("""UPDATE atlas_versions SET status = 'approved', approved_by = %s, approved_at = now()
                  WHERE case_id = %s AND version_type = %s AND version_id = %s""",
               (req.approved_by, case_id, version_type, version_id))
    db.execute("UPDATE atlas_cases SET updated_at = now() WHERE case_id = %s", (case_id,))
    return get_version(case_id, version_type, version_id)


# ── approvals ────────────────────────────────────────────────────────────────
class ApprovalCreate(BaseModel):
    stage: str
    decision: str
    approval_object: Dict[str, Any] = Field(default_factory=dict)
    user_text: Optional[str] = None
    affected_versions: Optional[Dict[str, Any]] = None
    user_id: Optional[str] = None


@router.post("/{case_id}/approvals")
def create_approval(case_id: str, req: ApprovalCreate):
    _case_exists(case_id)
    aid = new_id("apr")
    db.execute("""INSERT INTO atlas_approvals (approval_id, case_id, stage, approval_object, decision, user_text, affected_versions, user_id)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
               (aid, case_id, req.stage, db.jsonb(req.approval_object), req.decision, req.user_text,
                db.jsonb(req.affected_versions), req.user_id))
    return _iso(db.query_one("SELECT * FROM atlas_approvals WHERE approval_id = %s", (aid,)))


@router.get("/{case_id}/approvals")
def list_approvals(case_id: str):
    rows = db.query("SELECT * FROM atlas_approvals WHERE case_id = %s ORDER BY created_at", (case_id,))
    return {"results": [_iso(r) for r in rows]}


# ── executions ───────────────────────────────────────────────────────────────
class ExecutionStart(BaseModel):
    model_config = _ALLOW_MODEL_PREFIX
    execution_id: Optional[str] = None
    workflow_id: Optional[str] = None
    task_id: Optional[str] = None
    agent_role: Optional[str] = None
    operation_mode: Optional[str] = None
    model_profile: Optional[str] = None
    model_id: Optional[str] = None
    prompt_version: Optional[str] = None
    task: Optional[Dict[str, Any]] = None


class ExecutionFinish(BaseModel):
    model_config = _ALLOW_MODEL_PREFIX
    status: str
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    estimated_cost: Optional[float] = None
    latency_ms: Optional[int] = None
    retry_count: Optional[int] = None
    error_count: Optional[int] = None
    stop_reason: Optional[str] = None
    error: Optional[str] = None
    resume_point: Optional[Dict[str, Any]] = None
    result_summary: Optional[Dict[str, Any]] = None
    model_id: Optional[str] = None


@router.post("/{case_id}/executions")
def start_execution(case_id: str, req: ExecutionStart):
    _case_exists(case_id)
    eid = req.execution_id or new_id("exec")
    db.execute("""INSERT INTO atlas_executions (execution_id, case_id, workflow_id, task_id, agent_role, operation_mode,
                                                model_profile, model_id, prompt_version, task)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
               (eid, case_id, req.workflow_id, req.task_id, req.agent_role, req.operation_mode,
                req.model_profile, req.model_id, req.prompt_version, db.jsonb(req.task)))
    return _iso(db.query_one("SELECT * FROM atlas_executions WHERE execution_id = %s", (eid,)))


@router.patch("/{case_id}/executions/{execution_id}")
def finish_execution(case_id: str, execution_id: str, req: ExecutionFinish):
    r = db.query_one("SELECT 1 FROM atlas_executions WHERE execution_id = %s AND case_id = %s", (execution_id, case_id))
    if not r:
        raise HTTPException(status_code=404, detail="execution not found")
    total = (req.input_tokens or 0) + (req.output_tokens or 0) if (req.input_tokens is not None or req.output_tokens is not None) else None
    db.execute("""UPDATE atlas_executions SET status = %s, ended_at = now(), input_tokens = %s, output_tokens = %s,
                     total_tokens = %s, estimated_cost = %s, latency_ms = %s, retry_count = COALESCE(%s, retry_count),
                     error_count = COALESCE(%s, error_count), stop_reason = %s, error = %s,
                     resume_point = COALESCE(%s, resume_point), result_summary = %s, model_id = COALESCE(%s, model_id)
                  WHERE execution_id = %s""",
               (req.status, req.input_tokens, req.output_tokens, total, req.estimated_cost, req.latency_ms,
                req.retry_count, req.error_count, req.stop_reason, req.error, db.jsonb(req.resume_point),
                db.jsonb(req.result_summary), req.model_id, execution_id))
    return _iso(db.query_one("SELECT * FROM atlas_executions WHERE execution_id = %s", (execution_id,)))


@router.get("/{case_id}/executions")
def list_executions(case_id: str, limit: int = Query(200, ge=1, le=2000)):
    rows = db.query("SELECT * FROM atlas_executions WHERE case_id = %s ORDER BY started_at DESC LIMIT %s", (case_id, limit))
    return {"results": [_iso(r) for r in rows]}


# ── artifacts ────────────────────────────────────────────────────────────────
class ArtifactCreate(BaseModel):
    artifact_type: str
    content: Dict[str, Any]
    label: Optional[str] = None
    stage: Optional[str] = None
    version_refs: Optional[Dict[str, Any]] = None
    created_by_execution: Optional[str] = None


@router.post("/{case_id}/artifacts")
def create_artifact(case_id: str, req: ArtifactCreate):
    _case_exists(case_id)
    aid = new_id("art")
    db.execute("""INSERT INTO atlas_artifacts (artifact_id, case_id, artifact_type, label, stage, version_refs, content, created_by_execution)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
               (aid, case_id, req.artifact_type, req.label, req.stage, db.jsonb(req.version_refs),
                db.jsonb(req.content), req.created_by_execution))
    return _iso(db.query_one("SELECT * FROM atlas_artifacts WHERE artifact_id = %s", (aid,)))


@router.get("/{case_id}/artifacts")
def list_artifacts(case_id: str, artifact_type: Optional[str] = None, include_content: bool = False,
                   limit: int = Query(100, ge=1, le=1000)):
    where, params = ["case_id = %s"], [case_id]
    if artifact_type:
        where.append("artifact_type = %s"); params.append(artifact_type)
    cols = "*" if include_content else "artifact_id, case_id, artifact_type, label, stage, version_refs, created_by_execution, created_at"
    rows = db.query(f"SELECT {cols} FROM atlas_artifacts WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT %s",
                    (*params, limit))
    return {"results": [_iso(r) for r in rows]}


@router.get("/{case_id}/artifacts/{artifact_id}")
def get_artifact(case_id: str, artifact_id: str):
    r = db.query_one("SELECT * FROM atlas_artifacts WHERE case_id = %s AND artifact_id = %s", (case_id, artifact_id))
    if not r:
        raise HTTPException(status_code=404, detail="artifact not found")
    return _iso(r)


# ── screening results (Appendix C.1) ─────────────────────────────────────────
class ScreeningDecision(BaseModel):
    patent_id: str
    decision: str
    family_id: Optional[int] = None
    relation_type: Optional[str] = None
    relevance_level: Optional[str] = None
    target_candidate_ids: Optional[List[str]] = None
    reason: Optional[str] = None
    source_fields: Optional[List[str]] = None
    evidence: Optional[Any] = None
    evidence_locator: Optional[str] = None
    hold_reason: Optional[str] = None
    unresolved_issue: Optional[str] = None
    reading_question: Optional[str] = None


class ScreeningBatch(BaseModel):
    screening_result_version: str
    criteria_version: Optional[str] = None
    population_id: Optional[str] = None
    stage: Optional[str] = Field(None, description="first | second | rejudgment")
    processed_by_agent: Optional[str] = None
    execution_id: Optional[str] = None
    decisions: List[ScreeningDecision] = Field(..., min_length=1, max_length=5000)


@router.post("/{case_id}/screening")
def upsert_screening(case_id: str, req: ScreeningBatch):
    _case_exists(case_id)
    bad = [d.patent_id for d in req.decisions if d.decision not in DECISIONS]
    if bad:
        raise HTTPException(status_code=400, detail=f"decision must be one of {sorted(DECISIONS)}; bad ids: {bad[:10]}")
    req.decisions = _dedupe(req.decisions, lambda d: d.patent_id)
    # fill family_id from the corpus when the caller did not supply it
    ids = [d.patent_id for d in req.decisions if d.family_id is None]
    fam = {r["patent_id"]: r["family_id"] for r in db.query(
        "SELECT patent_id, family_id FROM patent_family_members WHERE patent_id = ANY(%s)", (ids,))} if ids else {}
    rows = [(case_id, req.screening_result_version, d.patent_id, d.family_id or fam.get(d.patent_id),
             req.population_id, req.stage, d.decision, d.relation_type, d.relevance_level, req.criteria_version,
             d.target_candidate_ids, d.reason, d.source_fields, db.jsonb(d.evidence), d.evidence_locator,
             d.hold_reason, d.unresolved_issue, d.reading_question, req.processed_by_agent, req.execution_id)
            for d in req.decisions]
    n = db.insert_many("""
        INSERT INTO atlas_screening_results (case_id, screening_result_version, patent_id, family_id, population_id, stage,
            decision, relation_type, relevance_level, criteria_version, target_candidate_ids, reason, source_fields,
            evidence, evidence_locator, hold_reason, unresolved_issue, reading_question, processed_by_agent, execution_id)
        VALUES %s
        ON CONFLICT (case_id, screening_result_version, patent_id) DO UPDATE SET
            family_id = EXCLUDED.family_id, population_id = EXCLUDED.population_id, stage = EXCLUDED.stage,
            decision = EXCLUDED.decision, relation_type = EXCLUDED.relation_type, relevance_level = EXCLUDED.relevance_level,
            criteria_version = EXCLUDED.criteria_version, target_candidate_ids = EXCLUDED.target_candidate_ids,
            reason = EXCLUDED.reason, source_fields = EXCLUDED.source_fields, evidence = EXCLUDED.evidence,
            evidence_locator = EXCLUDED.evidence_locator, hold_reason = EXCLUDED.hold_reason,
            unresolved_issue = EXCLUDED.unresolved_issue, reading_question = EXCLUDED.reading_question,
            processed_by_agent = EXCLUDED.processed_by_agent, execution_id = EXCLUDED.execution_id, updated_at = now()
    """, rows)
    return {"upserted": n, "screening_result_version": req.screening_result_version,
            "counts": screening_counts(case_id, req.screening_result_version, req.population_id)}


@router.get("/{case_id}/screening/counts")
def screening_counts(case_id: str, screening_result_version: str, population_id: Optional[str] = None):
    rows = db.query("""SELECT decision, relation_type, count(*) AS n FROM atlas_screening_results
                       WHERE case_id = %s AND screening_result_version = %s GROUP BY decision, relation_type""",
                    (case_id, screening_result_version))
    by_decision: Dict[str, int] = {}
    for r in rows:
        by_decision[r["decision"]] = by_decision.get(r["decision"], 0) + int(r["n"])
    processed = sum(by_decision.values())
    out = {"screening_result_version": screening_result_version, "by_decision": by_decision,
           "by_decision_and_relation": rows, "processed": processed}
    if population_id:
        pop = db.query_one("SELECT member_count FROM atlas_populations WHERE population_id = %s", (population_id,))
        if pop:
            unproc = db.query_one("""SELECT count(*) AS n FROM atlas_population_members m
                                     WHERE m.population_id = %s AND NOT EXISTS (
                                        SELECT 1 FROM atlas_screening_results s WHERE s.case_id = %s
                                        AND s.screening_result_version = %s AND s.patent_id = m.patent_id
                                        AND s.decision NOT IN ('UNPROCESSED', 'FAILED'))""",
                                  (population_id, case_id, screening_result_version))["n"]
            out["population_id"] = population_id
            out["population_members"] = pop["member_count"]
            out["not_yet_processed"] = int(unproc)
    return out


@router.get("/{case_id}/screening")
def list_screening(case_id: str, screening_result_version: str, decision: Optional[str] = None,
                   relation_type: Optional[str] = None, offset: int = Query(0, ge=0),
                   limit: int = Query(200, ge=1, le=5000)):
    where, params = ["case_id = %s", "screening_result_version = %s"], [case_id, screening_result_version]
    if decision:
        where.append("decision = %s"); params.append(decision)
    if relation_type:
        where.append("relation_type = %s"); params.append(relation_type)
    rows = db.query(f"SELECT * FROM atlas_screening_results WHERE {' AND '.join(where)} ORDER BY patent_id LIMIT %s OFFSET %s",
                    (*params, limit, offset))
    return {"offset": offset, "returned": len(rows), "results": [_iso(r) for r in rows]}


# ── classification results (Appendix C.2) ────────────────────────────────────
class ClassificationRow(BaseModel):
    patent_id: str
    classification_id: str
    classification_status: str
    family_id: Optional[int] = None
    source_fields: Optional[List[str]] = None
    evidence: Optional[Any] = None
    confidence: Optional[str] = None


class ClassificationBatch(BaseModel):
    taxonomy_version: str
    processed_by_agent: Optional[str] = None
    execution_id: Optional[str] = None
    rows: List[ClassificationRow] = Field(..., min_length=1, max_length=5000)


@router.post("/{case_id}/classifications")
def upsert_classifications(case_id: str, req: ClassificationBatch):
    _case_exists(case_id)
    req.rows = _dedupe(req.rows, lambda r: (r.patent_id, r.classification_id))
    ids = [r.patent_id for r in req.rows if r.family_id is None]
    fam = {r["patent_id"]: r["family_id"] for r in db.query(
        "SELECT patent_id, family_id FROM patent_family_members WHERE patent_id = ANY(%s)", (ids,))} if ids else {}
    rows = [(case_id, req.taxonomy_version, r.patent_id, r.classification_id, r.family_id or fam.get(r.patent_id),
             r.classification_status, r.source_fields, db.jsonb(r.evidence), r.confidence,
             req.processed_by_agent, req.execution_id) for r in req.rows]
    n = db.insert_many("""
        INSERT INTO atlas_classification_results (case_id, taxonomy_version, patent_id, classification_id, family_id,
            classification_status, source_fields, evidence, confidence, processed_by_agent, execution_id)
        VALUES %s
        ON CONFLICT (case_id, taxonomy_version, patent_id, classification_id) DO UPDATE SET
            family_id = EXCLUDED.family_id, classification_status = EXCLUDED.classification_status,
            source_fields = EXCLUDED.source_fields, evidence = EXCLUDED.evidence, confidence = EXCLUDED.confidence,
            processed_by_agent = EXCLUDED.processed_by_agent, execution_id = EXCLUDED.execution_id
    """, rows)
    return {"upserted": n}


@router.get("/{case_id}/classifications")
def list_classifications(case_id: str, taxonomy_version: str, classification_id: Optional[str] = None,
                         offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=5000)):
    where, params = ["case_id = %s", "taxonomy_version = %s"], [case_id, taxonomy_version]
    if classification_id:
        where.append("classification_id = %s"); params.append(classification_id)
    rows = db.query(f"SELECT * FROM atlas_classification_results WHERE {' AND '.join(where)} ORDER BY patent_id, classification_id LIMIT %s OFFSET %s",
                    (*params, limit, offset))
    summary = db.query("""SELECT classification_id, classification_status, count(*) AS n,
                                 count(DISTINCT family_id) AS families
                          FROM atlas_classification_results WHERE case_id = %s AND taxonomy_version = %s
                          GROUP BY 1, 2 ORDER BY 1, 2""", (case_id, taxonomy_version))
    return {"offset": offset, "returned": len(rows), "summary": summary, "results": [_iso(r) for r in rows]}


# ── reading results (Sub_Agent_4) ────────────────────────────────────────────
class ReadingRow(BaseModel):
    patent_id: str
    family_id: Optional[int] = None
    operation_mode: Optional[str] = None
    reading_scope: Optional[List[str]] = None
    technical_summary: Optional[str] = None
    ai_extracted_fields: Optional[Any] = None
    evidence: Optional[Any] = None
    problem_solution_relations: Optional[Any] = None
    unresolved_issues: Optional[Any] = None
    screening_recommendation: Optional[Any] = None


class ReadingBatch(BaseModel):
    reading_result_version: str
    execution_id: Optional[str] = None
    rows: List[ReadingRow] = Field(..., min_length=1, max_length=1000)


@router.post("/{case_id}/readings")
def upsert_readings(case_id: str, req: ReadingBatch):
    _case_exists(case_id)
    req.rows = _dedupe(req.rows, lambda r: r.patent_id)
    ids = [r.patent_id for r in req.rows if r.family_id is None]
    fam = {r["patent_id"]: r["family_id"] for r in db.query(
        "SELECT patent_id, family_id FROM patent_family_members WHERE patent_id = ANY(%s)", (ids,))} if ids else {}
    rows = [(case_id, req.reading_result_version, r.patent_id, r.family_id or fam.get(r.patent_id), r.operation_mode,
             r.reading_scope, r.technical_summary, db.jsonb(r.ai_extracted_fields), db.jsonb(r.evidence),
             db.jsonb(r.problem_solution_relations), db.jsonb(r.unresolved_issues),
             db.jsonb(r.screening_recommendation), req.execution_id) for r in req.rows]
    n = db.insert_many("""
        INSERT INTO atlas_reading_results (case_id, reading_result_version, patent_id, family_id, operation_mode,
            reading_scope, technical_summary, ai_extracted_fields, evidence, problem_solution_relations,
            unresolved_issues, screening_recommendation, execution_id)
        VALUES %s
        ON CONFLICT (case_id, reading_result_version, patent_id) DO UPDATE SET
            family_id = EXCLUDED.family_id, operation_mode = EXCLUDED.operation_mode, reading_scope = EXCLUDED.reading_scope,
            technical_summary = EXCLUDED.technical_summary, ai_extracted_fields = EXCLUDED.ai_extracted_fields,
            evidence = EXCLUDED.evidence, problem_solution_relations = EXCLUDED.problem_solution_relations,
            unresolved_issues = EXCLUDED.unresolved_issues, screening_recommendation = EXCLUDED.screening_recommendation,
            execution_id = EXCLUDED.execution_id
    """, rows)
    return {"upserted": n}


@router.get("/{case_id}/readings")
def list_readings(case_id: str, reading_result_version: str, patent_ids: Optional[str] = None,
                  offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)):
    where, params = ["case_id = %s", "reading_result_version = %s"], [case_id, reading_result_version]
    if patent_ids:
        where.append("patent_id = ANY(%s)"); params.append([p.strip() for p in patent_ids.split(",") if p.strip()])
    rows = db.query(f"SELECT * FROM atlas_reading_results WHERE {' AND '.join(where)} ORDER BY patent_id LIMIT %s OFFSET %s",
                    (*params, limit, offset))
    return {"offset": offset, "returned": len(rows), "results": [_iso(r) for r in rows]}


# ── metric results (Appendix C.3) ────────────────────────────────────────────
class MetricRow(BaseModel):
    metric_name: str
    value: Optional[float] = None
    display_name: Optional[str] = None
    unit: Optional[str] = None
    aggregation_unit: Optional[str] = None
    entity_key: Optional[str] = None
    population_id: Optional[str] = None
    query_id: Optional[str] = None
    source_tool: Optional[str] = None
    source_execution_id: Optional[str] = None
    score_version: Optional[str] = None
    calculation_type: Optional[str] = None
    derived_from: Optional[Any] = None


class MetricBatch(BaseModel):
    rows: List[MetricRow] = Field(..., min_length=1, max_length=5000)


@router.post("/{case_id}/metrics")
def insert_metrics(case_id: str, req: MetricBatch):
    _case_exists(case_id)
    rows = [(new_id("met"), case_id, r.metric_name, r.display_name, r.value, r.unit, r.aggregation_unit, r.entity_key,
             r.population_id, r.query_id, r.source_tool, r.source_execution_id, r.score_version, r.calculation_type,
             db.jsonb(r.derived_from)) for r in req.rows]
    n = db.insert_many("""
        INSERT INTO atlas_metric_results (metric_id, case_id, metric_name, display_name, value, unit, aggregation_unit,
            entity_key, population_id, query_id, source_tool, source_execution_id, score_version, calculation_type, derived_from)
        VALUES %s
    """, rows)
    return {"inserted": n}


@router.get("/{case_id}/metrics")
def list_metrics(case_id: str, metric_name: Optional[str] = None, population_id: Optional[str] = None,
                 limit: int = Query(1000, ge=1, le=10000)):
    where, params = ["case_id = %s"], [case_id]
    if metric_name:
        where.append("metric_name = %s"); params.append(metric_name)
    if population_id:
        where.append("population_id = %s"); params.append(population_id)
    rows = db.query(f"SELECT * FROM atlas_metric_results WHERE {' AND '.join(where)} ORDER BY created_at LIMIT %s",
                    (*params, limit))
    return {"results": [_iso(r) for r in rows]}


# ── external facts (Appendix C.4) ────────────────────────────────────────────
class ExternalFact(BaseModel):
    normalized_fact: str
    agent_role: Optional[str] = None
    source_title: Optional[str] = None
    publisher: Optional[str] = None
    source_type: Optional[str] = None
    source_url: Optional[str] = None
    publication_date: Optional[date] = None
    event_date: Optional[date] = None
    retrieval_date: Optional[date] = None
    relevant_section: Optional[str] = None
    minimal_quote: Optional[str] = Field(None, max_length=1000)
    ai_summary: Optional[str] = None
    information_state: Optional[str] = None
    patent_relation_status: Optional[str] = None
    related_patent_ids: Optional[List[str]] = None
    allowed_usage_scope: str = "INTERNAL_ONLY"
    execution_id: Optional[str] = None


class ExternalFactBatch(BaseModel):
    facts: List[ExternalFact] = Field(..., min_length=1, max_length=500)


@router.post("/{case_id}/external_facts")
def insert_facts(case_id: str, req: ExternalFactBatch):
    _case_exists(case_id)
    rows = [(new_id("fact"), case_id, f.agent_role, f.normalized_fact, f.source_title, f.publisher, f.source_type,
             f.source_url, f.publication_date, f.event_date, f.retrieval_date, f.relevant_section, f.minimal_quote,
             f.ai_summary, f.information_state, f.patent_relation_status, f.related_patent_ids,
             f.allowed_usage_scope, f.execution_id) for f in req.facts]
    n = db.insert_many("""
        INSERT INTO atlas_external_facts (fact_id, case_id, agent_role, normalized_fact, source_title, publisher, source_type,
            source_url, publication_date, event_date, retrieval_date, relevant_section, minimal_quote, ai_summary,
            information_state, patent_relation_status, related_patent_ids, allowed_usage_scope, execution_id)
        VALUES %s
    """, rows)
    return {"inserted": n}


@router.get("/{case_id}/external_facts")
def list_facts(case_id: str, agent_role: Optional[str] = None, limit: int = Query(500, ge=1, le=5000)):
    where, params = ["case_id = %s"], [case_id]
    if agent_role:
        where.append("agent_role = %s"); params.append(agent_role)
    rows = db.query(f"SELECT * FROM atlas_external_facts WHERE {' AND '.join(where)} ORDER BY created_at LIMIT %s",
                    (*params, limit))
    return {"results": [_iso(r) for r in rows]}
