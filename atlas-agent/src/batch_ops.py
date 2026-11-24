"""
Programmatic batch operations where an agentic loop would be slow and unpredictable:

  screening_batches  - Sub_Agent_3 FIRST_SCREENING_EXECUTION / SECOND_SCREENING / REJUDGMENT over a population
  reading_batches    - Sub_Agent_4 CLASSIFICATION_READING / DETAILED_TECHNICAL_READING over reading targets

Each batch is one model call (thinking off, structured tool call). Batches run `batch_concurrency`
at a time in threads; results are written through atlas-api as soon as a batch returns, so a run
cut off by the time guard resumes by re-running the same mode (decided records are skipped).
A batch that overruns max_tokens is split into single-record batches and retried.
"""
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import agent_runner as AR
import config
import llm

log = logging.getLogger("atlas.batch")

SCREENING_TOOL = {
    "name": "submit_screening_decisions",
    "description": "Return one decision per record id listed in the batch.",
    "input_schema": {"type": "object", "properties": {
        "decisions": {"type": "array", "items": {"type": "object", "properties": {
            "patent_id": {"type": "string"},
            "decision": {"type": "string", "enum": ["INCLUDE", "EXCLUDE", "HOLD"]},
            "relation_type": {"type": "string", "enum": ["DIRECT", "INFERRED", "UNVERIFIED"]},
            "relevance_level": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
            "target_candidate_ids": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
            "source_fields": {"type": "array", "items": {"type": "string"}},
            "evidence_locator": {"type": "string"},
            "hold_reason": {"type": "string"},
            "reading_question": {"type": "string"}},
            "required": ["patent_id", "decision", "relation_type", "reason"]}}},
        "required": ["decisions"]},
}

SCREENING_SYSTEM = """You are Sub_Agent_3 performing {stage_label} screening for a patent landscape case.
Apply ONLY the approved criteria below to each record. Decide INCLUDE, EXCLUDE or HOLD per record.

Relevance rules (04_Sub_Agent_3 sections 6-7):
- DIRECT: explicit technical relationship to the approved scope. INFERRED: multiple technically connected
  features align (INFERRED + HIGH may be included; INFERRED + MEDIUM -> HOLD unless criteria say otherwise).
- Keyword presence alone does not justify INCLUDE; absence alone does not justify EXCLUDE.
- Never combine unrelated claims or embodiments to manufacture relevance.
- HOLD when information is insufficient, the record sits on a criteria boundary, or a human choice is
  required; always give hold_reason and a concrete reading_question for HOLD.
- Use only the text shown. {fields_note}
- reason: one or two sentences citing the field (title / abstract / claims) that supports the decision.
  evidence_locator: e.g. "claim 1", "abstract". Keep every text field short.

Return exactly one decision for EVERY record id listed, by calling submit_screening_decisions once.
Do not write prose."""

READING_TOOL = {
    "name": "submit_reading_results",
    "description": "Return reading results and classifications for every patent in the batch.",
    "input_schema": {"type": "object", "properties": {
        "readings": {"type": "array", "items": {"type": "object", "properties": {
            "patent_id": {"type": "string"},
            "reading_scope": {"type": "array", "items": {"type": "string"}},
            "technical_summary": {"type": "string"},
            "ai_extracted_fields": {"type": "array", "items": {"type": "object", "properties": {
                "field_name": {"type": "string", "enum": ["PROBLEM", "SOLUTION", "TECHNICAL_EFFECT", "BACKGROUND_TECHNOLOGY"]},
                "value": {"type": "string"},
                "extraction_status": {"type": "string", "enum": ["EXPLICIT", "INFERRED", "NOT_FOUND", "INSUFFICIENT_INFORMATION", "CONFLICTING"]},
                "source_fields": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "string"}, "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
                "limitations": {"type": "string"}}, "required": ["field_name", "value", "extraction_status", "confidence"]}},
            "evidence": {"type": "array", "items": {"type": "object", "properties": {
                "claim_number": {"type": "integer"}, "source_field": {"type": "string"},
                "supporting_text_summary": {"type": "string"},
                "support_type": {"type": "string", "enum": ["DIRECT_SUPPORT", "PARTIAL_SUPPORT", "CONTRADICTS", "BACKGROUND_ONLY", "NOT_FOUND_IN_REVIEWED_SCOPE", "UNVERIFIED"]}}}},
            "problem_solution_relations": {"type": "array", "items": {"type": "object", "properties": {
                "problem": {"type": "string"}, "solution": {"type": "string"}, "mechanism_or_condition": {"type": "string"},
                "effect": {"type": "string"}, "relation_state": {"type": "string", "enum": ["EXPLICIT", "AI_INFERRED"]}}}},
            "classifications": {"type": "array", "items": {"type": "object", "properties": {
                "classification_id": {"type": "string"},
                "classification_status": {"type": "string", "enum": ["CONFIRMED", "PROVISIONAL", "ON_HOLD", "NOT_EVALUATED"]},
                "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
                "source_fields": {"type": "array", "items": {"type": "string"}}, "evidence": {"type": "string"}},
                "required": ["classification_id", "classification_status"]}},
            "unresolved_issues": {"type": "array", "items": {"type": "string"}},
            "screening_recommendation": {"type": "object", "properties": {
                "recommendation": {"type": "string", "enum": ["INCLUDE", "EXCLUDE", "HOLD", "NO_CHANGE"]}, "reason": {"type": "string"}}},
            "taxonomy_change_proposal": {"type": "string"}},
            "required": ["patent_id", "technical_summary", "ai_extracted_fields", "classifications"]}}},
        "required": ["readings"]},
}

READING_SYSTEM = """You are Sub_Agent_4 reading patents for a landscape case (05_Sub_Agent_4). For each patent you receive
title, abstract and claims (claims may be truncated; if so say NOT_FOUND_IN_REVIEWED_SCOPE rather than guessing).

Tasks per patent:
1. technical_summary (max 120 words): target/use, problem, solution, key materials/structure/process, claimed scope.
   Distinguish independent and dependent claims; never import dependent limitations into claim 1.
2. ai_extracted_fields: PROBLEM, SOLUTION, TECHNICAL_EFFECT, BACKGROUND_TECHNOLOGY (value max 40 words each) with
   extraction_status, evidence (field + claim number or short quote, max 25 words) and confidence.
   These are AI-derived fields, not source fields.
3. evidence: at most 6 claim-level locators that support the classification and summary (summary max 25 words each).
4. problem_solution_relations: at most 4; connect which means addresses which problem, under what condition, with
   what effect. Mark EXPLICIT vs AI_INFERRED. Do not connect labels merely because they co-occur.
5. classifications: apply the approved taxonomy below by definition and evidence, not by word presence.
   Use the taxonomy's classification ids exactly. Multi-label only where the taxonomy allows. If nothing fits,
   use ON_HOLD and put a taxonomy_change_proposal (max 40 words).
6. screening_recommendation only if a reading question was attached (do not change official decisions yourself).

Be concise: the whole response for the batch must stay well inside the output limit. Call submit_reading_results
exactly once with an entry for EVERY patent id in the batch. No prose."""


def _records_text(records, include_claims, claims_chars):
    out = []
    for i, r in enumerate(records, 1):
        s = f"### Record {i}  patent_id={r['patent_id']}  family_id={r.get('family_id')}  grant_year={r.get('grant_year')}\n"
        s += f"TITLE: {r.get('title','')}\nABSTRACT: {r.get('abstract','')}\n"
        if include_claims:
            c = r.get("claims") or ""
            if claims_chars and len(c) > claims_chars:
                c = c[:claims_chars] + f"\n[claims truncated at {claims_chars} chars of {len(c)}]"
            s += f"CLAIMS: {c}\n"
        out.append(s)
    return "\n".join(out)


def _call(profile, system, user, tool, usage, max_tokens):
    """One structured call; retries once when the model answers without the tool call (not on max_tokens)."""
    last = None
    for attempt in range(2):
        resp = llm.converse(profile, system, [{"role": "user", "content": [{"text": user}]}], tools=[tool],
                            usage=usage, max_tokens=max_tokens)
        last = resp
        uses = llm.tool_uses(resp["content"])
        if uses and uses[0].get("input"):
            return resp, uses[0]["input"]
        if resp["stop_reason"] == "max_tokens":
            return resp, None
        log.warning("batch call returned no tool input (stop=%s); retrying", resp["stop_reason"])
    return last, None


# ─────────────────────────────────────────────────────────────────────────────
def screening_batches(api, case_id, execution_id, population_id, screening_result_version, criteria_version,
                      criteria_text, scope_text, stage, time_left_ms, usage, include_claims=False, claims_chars=6000,
                      batch_size=None, max_batches=None, profile=None, patent_ids=None, target_candidate_ids=None):
    profile = profile or config.AGENT_PROFILES["Screening_Batch"]
    batch_size = batch_size or config.LIMITS["screening_batch_size"]
    conc = config.LIMITS["batch_concurrency"]
    max_tokens = config.MODEL_PROFILES[profile]["max_tokens"]
    stage_label = {"first": "first-stage (title/abstract)", "second": "second-stage (claims included)", "rejudgment": "re-judgment"}.get(stage, stage)
    fields_note = ("Title, abstract AND claims are provided." if include_claims else
                   "Only title and abstract are provided; when claims would be needed to decide, use HOLD with a reading_question.")
    system = [AR.load_prompt("00_common_prompt.md"),
              SCREENING_SYSTEM.format(stage_label=stage_label, fields_note=fields_note) +
              f"\n\n## APPROVED SCOPE\n{scope_text}\n\n## APPROVED SCREENING CRITERIA (version {criteria_version})\n{criteria_text}"]

    done_batches, processed, errors = 0, 0, []
    singles = set()                       # ids that must be screened alone (batch overran max_tokens)
    explicit = list(dict.fromkeys(patent_ids)) if patent_ids else None
    if explicit is not None:
        already = {r["patent_id"] for r in api.list_screening(case_id, screening_result_version=screening_result_version, limit=5000)["results"]
                   if r["decision"] not in ("UNPROCESSED", "FAILED")}
        explicit = [p for p in explicit if p not in already]

    def fetch_records(ids):
        tx = api.patents_text(ids, include_claims=include_claims, claims_chars=claims_chars if include_claims else 0)
        return tx["results"]

    def process(records):
        ids = [r["patent_id"] for r in records]
        user = ("Screen the following records. Return one decision per patent_id listed.\n"
                + (f"Target candidate ids: {target_candidate_ids}\n" if target_candidate_ids else "")
                + _records_text(records, include_claims, 0))
        try:
            resp, inp = _call(profile, system, user, SCREENING_TOOL, usage, max_tokens)
        except Exception as e:
            return {"ids": ids, "error": f"model call failed: {str(e)[:200]}", "rows": []}
        if inp is None and resp["stop_reason"] == "max_tokens":
            return {"ids": ids, "max_tokens": True, "rows": []}
        decisions = (inp or {}).get("decisions") or []
        by_id = {str(d.get("patent_id")): d for d in decisions if str(d.get("patent_id")) in ids}
        rows = []
        for pid in ids:
            d = by_id.get(pid)
            if d:
                d = {k: v for k, v in d.items() if k in ("patent_id", "decision", "relation_type", "relevance_level", "target_candidate_ids",
                                                          "reason", "source_fields", "evidence_locator", "hold_reason", "reading_question")}
                d["patent_id"] = pid
                d["source_fields"] = d.get("source_fields") or (["title", "abstract", "claims"] if include_claims else ["title", "abstract"])
                rows.append(d)
            else:
                rows.append({"patent_id": pid, "decision": "UNPROCESSED", "relation_type": "UNVERIFIED",
                             "reason": "model returned no decision for this record in the batch; re-run"})
        return {"ids": ids, "rows": rows}

    pool = ThreadPoolExecutor(max_workers=conc)
    try:
        while True:
            if time_left_ms() < config.LIMITS["min_remaining_ms"] or (max_batches and done_batches >= max_batches):
                break
            # ── gather up to conc chunks
            chunks = []
            if explicit is not None:
                while explicit and len(chunks) < conc:
                    if explicit[0] in singles:
                        chunks.append([explicit.pop(0)])
                    else:
                        take = []
                        while explicit and len(take) < batch_size and explicit[0] not in singles:
                            take.append(explicit.pop(0))
                        chunks.append(take)
                chunk_records = [fetch_records(c) for c in chunks]
            else:
                m = api.population_members(population_id, limit=batch_size * conc, with_text=True, include_claims=include_claims,
                                           case_id=case_id, unscreened_in_version=screening_result_version)
                recs = m["results"]
                if include_claims and claims_chars:
                    for r in recs:
                        if r.get("claims") and len(r["claims"]) > claims_chars:
                            r["claims"] = r["claims"][:claims_chars] + f"\n[claims truncated at {claims_chars} chars]"
                chunk_records, cur = [], []
                for r in recs:
                    if r["patent_id"] in singles:
                        if cur:
                            chunk_records.append(cur); cur = []
                        chunk_records.append([r])
                    else:
                        cur.append(r)
                        if len(cur) == batch_size:
                            chunk_records.append(cur); cur = []
                if cur:
                    chunk_records.append(cur)
                chunk_records = chunk_records[:conc]
            chunk_records = [c for c in chunk_records if c]
            if not chunk_records:
                break
            results = list(pool.map(process, chunk_records))
            for res in results:
                if res.get("max_tokens"):
                    if len(res["ids"]) > 1:
                        singles.update(res["ids"])
                        if explicit is not None:
                            explicit = res["ids"] + explicit
                        log.warning("screening batch of %d overran max_tokens; re-queued as singles", len(res["ids"]))
                    else:
                        api.upsert_screening(case_id, screening_result_version=screening_result_version, criteria_version=criteria_version,
                                             population_id=population_id, stage=stage, processed_by_agent="Sub_Agent_3", execution_id=execution_id,
                                             decisions=[{"patent_id": res["ids"][0], "decision": "FAILED", "relation_type": "UNVERIFIED",
                                                         "reason": "model output exceeded the token limit even for a single record"}])
                        errors.append(f"{res['ids'][0]}: max_tokens on single record")
                    continue
                if res.get("error"):
                    errors.append(res["error"])
                    continue
                api.upsert_screening(case_id, screening_result_version=screening_result_version, criteria_version=criteria_version,
                                     population_id=population_id, stage=stage, processed_by_agent="Sub_Agent_3",
                                     execution_id=execution_id, decisions=res["rows"])
                processed += len(res["rows"])
                done_batches += 1
            log.info("screening: %d batches, %d records so far (%s)", done_batches, processed, screening_result_version)
            if len(errors) >= 3:
                break
    finally:
        pool.shutdown(wait=False)

    counts = api.screening_counts(case_id, screening_result_version=screening_result_version,
                                  **({"population_id": population_id} if population_id else {}))
    remaining = counts.get("not_yet_processed")
    if explicit is not None:
        remaining = len(explicit)
    complete = (remaining == 0) and not errors
    return {
        "status": "Completed" if complete else "Partially completed",
        "summary": f"{stage_label} screening: {processed} records decided in {done_batches} batches this run; "
                   f"{remaining if remaining is not None else '?'} remaining. Counts: {counts.get('by_decision')}",
        "counts": counts, "batches": done_batches, "processed_this_run": processed, "errors": errors,
        "resume_point": None if complete else {"population_id": population_id, "screening_result_version": screening_result_version,
                                                "remaining": remaining, "remaining_patent_ids": explicit if explicit is not None else None,
                                                "next_action": "re-run the same operation; already-decided records are skipped"},
    }


# ─────────────────────────────────────────────────────────────────────────────
def reading_batches(api, case_id, execution_id, patent_ids, reading_result_version, taxonomy_version, taxonomy_text,
                    scope_text, reading_questions, time_left_ms, usage, operation_mode="CLASSIFICATION_READING",
                    claims_chars=12000, batch_size=None, max_batches=None, profile=None):
    profile = profile or config.AGENT_PROFILES["Reading_Batch"]
    batch_size = batch_size or config.LIMITS["reading_batch_size"]
    conc = config.LIMITS["batch_concurrency"]
    max_tokens = config.MODEL_PROFILES[profile]["max_tokens"]
    system = [AR.load_prompt("00_common_prompt.md"),
              READING_SYSTEM + f"\n\n## APPROVED SCOPE\n{scope_text}\n\n## APPROVED TAXONOMY (version {taxonomy_version})\n{taxonomy_text}"]
    already = {r["patent_id"] for r in api.list_readings(case_id, reading_result_version=reading_result_version, limit=1000)["results"]}
    todo = [p for p in dict.fromkeys(patent_ids) if p not in already]
    singles = set()
    done_batches, processed, errors = 0, 0, []
    rq = reading_questions or {}

    def process(chunk):
        tx = api.patents_text(chunk, include_claims=True, claims_chars=claims_chars)
        records = tx["results"]
        if not records:
            return {"ids": chunk, "rows": [], "cls": [], "missing": chunk, "error": "no text found"}
        for r in records:
            if r.get("claims_truncated"):
                r["claims"] = (r.get("claims") or "") + f"\n[claims truncated at {claims_chars} of {r.get('claims_chars_total')} chars]"
        ids = [r["patent_id"] for r in records]
        questions = "\n".join(f"- {pid}: {q}" for pid, q in rq.items() if pid in chunk)
        user = (f"Operation mode: {operation_mode}\nRead the following patents.\n"
                + (f"Reading questions:\n{questions}\n" if questions else "")
                + _records_text(records, True, 0))
        try:
            resp, inp = _call(profile, system, user, READING_TOOL, usage, max_tokens)
        except Exception as e:
            return {"ids": ids, "rows": [], "cls": [], "missing": ids, "error": f"model call failed: {str(e)[:200]}"}
        if inp is None and resp["stop_reason"] == "max_tokens":
            return {"ids": ids, "rows": [], "cls": [], "missing": ids, "max_tokens": True}
        rows, cls_rows = [], []
        for rd in (inp or {}).get("readings") or []:
            pid = str(rd.get("patent_id"))
            if pid not in ids:
                continue
            rows.append({"patent_id": pid, "operation_mode": operation_mode,
                         "reading_scope": rd.get("reading_scope") or ["title", "abstract", "claims"],
                         "technical_summary": rd.get("technical_summary"), "ai_extracted_fields": rd.get("ai_extracted_fields"),
                         "evidence": rd.get("evidence"), "problem_solution_relations": rd.get("problem_solution_relations"),
                         "unresolved_issues": [{"issue": u} for u in (rd.get("unresolved_issues") or [])] +
                                              ([{"taxonomy_change_proposal": rd["taxonomy_change_proposal"]}] if rd.get("taxonomy_change_proposal") else []),
                         "screening_recommendation": rd.get("screening_recommendation")})
            for c in rd.get("classifications") or []:
                cls_rows.append({"patent_id": pid, "classification_id": c["classification_id"],
                                 "classification_status": c["classification_status"], "confidence": c.get("confidence"),
                                 "source_fields": c.get("source_fields"), "evidence": {"text": c.get("evidence")} if c.get("evidence") else None})
        got = {r["patent_id"] for r in rows}
        return {"ids": ids, "rows": rows, "cls": cls_rows, "missing": [p for p in ids if p not in got]}

    pool = ThreadPoolExecutor(max_workers=conc)
    try:
        while todo:
            if time_left_ms() < config.LIMITS["min_remaining_ms"] or (max_batches and done_batches >= max_batches):
                break
            chunks = []
            while todo and len(chunks) < conc:
                if todo[0] in singles:
                    chunks.append([todo.pop(0)])
                else:
                    take = []
                    while todo and len(take) < batch_size and todo[0] not in singles:
                        take.append(todo.pop(0))
                    chunks.append(take)
            results = list(pool.map(process, chunks))
            for res in results:
                if res.get("max_tokens"):
                    if len(res["ids"]) > 1:
                        singles.update(res["ids"]); todo = res["ids"] + todo
                        log.warning("reading batch of %d overran max_tokens; re-queued as singles", len(res["ids"]))
                    else:
                        errors.append(f"{res['ids'][0]}: output exceeded max_tokens even alone; skipped")
                    continue
                if res.get("error"):
                    errors.append(res["error"])
                if res["rows"]:
                    api.upsert_readings(case_id, reading_result_version=reading_result_version, rows=res["rows"], execution_id=execution_id)
                if res["cls"]:
                    api.upsert_classifications(case_id, taxonomy_version=taxonomy_version, rows=res["cls"],
                                               processed_by_agent="Sub_Agent_4", execution_id=execution_id)
                if res["missing"] and not res.get("error"):
                    # model skipped a record: try it alone once
                    for p in res["missing"]:
                        if p not in singles:
                            singles.add(p); todo.insert(0, p)
                        else:
                            errors.append(f"{p}: no reading returned twice; skipped")
                processed += len(res["rows"])
                done_batches += 1
            log.info("reading: %d batches, %d patents so far, %d remaining", done_batches, processed, len(todo))
            if len(errors) >= 6:
                break
    finally:
        pool.shutdown(wait=False)

    cls = api.list_classifications(case_id, taxonomy_version=taxonomy_version, limit=1)
    complete = not todo and not errors
    return {
        "status": "Completed" if complete else "Partially completed",
        "summary": f"reading: {processed} patents read in {done_batches} batches this run; {len(todo)} remaining. "
                   f"Classification summary: {cls.get('summary')}",
        "counts": {"read_this_run": processed, "remaining": len(todo), "classification_summary": cls.get("summary")},
        "errors": errors,
        "resume_point": None if complete else {"remaining_patent_ids": todo, "reading_result_version": reading_result_version,
                                                "taxonomy_version": taxonomy_version, "next_action": "re-run with the remaining ids"},
    }
