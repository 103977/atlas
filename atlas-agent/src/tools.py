"""
Tool registry for all agents: Converse tool specs + dispatcher. Every tool is a thin, validated
wrapper around atlas-api, the CPC resolver, or the whitelisted web tools. Tools never reach the
database directly.

ctx (dict) carries: api, case_id, execution_id, agent_role, usage, cpc, extra_domains,
run_sub_agent (callable, Main Agent only), approve/record callbacks (Main Agent only).
"""
import json
import logging

import web_tools

log = logging.getLogger("atlas.tools")

SEARCH_SPEC_PROPS = {
    "groups": {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
               "description": "AND of OR-groups. Inner list = synonyms/alternatives OR'd; groups AND'd."},
    "exclude": {"type": "array", "items": {"type": "string"}, "description": "NOT terms (last resort)"},
    "fields": {"type": "array", "items": {"type": "string", "enum": ["title_abstract", "claims"]}},
    "cpc_subclasses": {"type": "array", "items": {"type": "string"}},
    "cpc_groups": {"type": "array", "items": {"type": "string"}},
    "include_cpc_descendants": {"type": "boolean"},
    "grant_year_from": {"type": "integer"}, "grant_year_to": {"type": "integer"},
    "legal_status": {"type": "array", "items": {"type": "string", "enum": ["active", "lapsed", "expired"]}},
    "owner_keys": {"type": "array", "items": {"type": "string"}},
    "within_population_id": {"type": "string"},
}

SPECS = {}


def tool(name, description, properties, required=None):
    SPECS[name] = {"name": name, "description": description,
                   "input_schema": {"type": "object", "properties": properties, "required": required or []}}


# ── case / artifacts / versions (all agents) ─────────────────────────────────
tool("get_case_summary", "Turn-start review bundle: case, approved and pending versions, approvals, populations, "
     "screening counts, artifacts (ids + types), usage.", {})
tool("get_artifact", "Fetch a stored artifact by id (full JSON content).", {"artifact_id": {"type": "string"}}, ["artifact_id"])
tool("list_artifacts", "List artifacts of the case, optionally by type.", {"artifact_type": {"type": "string"}, "limit": {"type": "integer"}})
tool("store_artifact", "Store a JSON artifact (term_dictionary, query_branches, taxonomy_draft, screening_criteria, "
     "approval_package, preliminary_query_evaluations, analysis, chart_spec, research_findings, ...). Returns artifact_id.",
     {"artifact_type": {"type": "string"}, "label": {"type": "string"}, "stage": {"type": "string"},
      "version_refs": {"type": "object"}, "content": {"type": "object"}}, ["artifact_type", "content"])
tool("propose_version", "Propose a new version of one of the 14 spec version types (status proposed). Only the Main Agent approves.",
     {"version_type": {"type": "string"}, "version_id": {"type": "string"}, "parent_version_id": {"type": "string"},
      "content": {"type": "object"}}, ["version_type", "version_id", "content"])
tool("list_versions", "List versions (optionally by type/status).", {"version_type": {"type": "string"}, "status": {"type": "string"}, "include_content": {"type": "boolean"}})
tool("get_version", "Get one version with content.", {"version_type": {"type": "string"}, "version_id": {"type": "string"}}, ["version_type", "version_id"])

# ── CPC ──────────────────────────────────────────────────────────────────────
tool("resolve_cpc", "Map a plain-language concept to CPC subclasses: a classification specialist proposes codes, each code is "
     "VERIFIED against the official table and annotated with title, corpus counts, corpus share and measured breadth; "
     "optionally retrieves and selects relevant groups inside the verified subclasses. Use the returned candidate_terms "
     "as text-search hints.", {"query": {"type": "string"}, "max_codes": {"type": "integer"}, "resolve_groups": {"type": "boolean"}}, ["query"])
tool("lookup_cpc_subclass", "Verify one CPC subclass code: official title, corpus counts, breadth, top groups.", {"code": {"type": "string"}}, ["code"])
tool("search_cpc_groups", "Find CPC groups by title similarity, optionally inside given subclasses (comma-separated). Returns code, level, title, family count.",
     {"q": {"type": "string"}, "subclasses": {"type": "string"}, "limit": {"type": "integer"}}, ["q"])
tool("get_cpc_group", "Verify one CPC group code: title, full title path, ancestors, children, descendant count, corpus counts.", {"code": {"type": "string"}}, ["code"])

# ── search / populations ─────────────────────────────────────────────────────
tool("search_count", "Count hits for a search spec (groups AND'd, terms OR'd) with per-term and per-group contribution counts. Cheap; use for branch evaluation.",
     SEARCH_SPEC_PROPS, ["groups"])
tool("search_preview", "Sample records for a search spec with title, abstract, matched fields and matched terms. "
     "sample_mode top|stratified|random, limit <= 200. Use stratified for the ~100-record preliminary review.",
     {**SEARCH_SPEC_PROPS, "limit": {"type": "integer"}, "offset": {"type": "integer"},
      "sample_mode": {"type": "string", "enum": ["top", "stratified", "random"]},
      "include_claims": {"type": "boolean"}, "claims_chars": {"type": "integer"}}, ["groups"])
tool("create_population", "Execute a search spec and STORE the full matching set permanently (search_id = population_id). "
     "Provide query_id (e.g. Q1) and query_version. Returns member_count, family_count, stored_population_complete, sample.",
     {**SEARCH_SPEC_PROPS, "query_id": {"type": "string"}, "query_version": {"type": "string"}, "label": {"type": "string"},
      "sample_limit": {"type": "integer"}}, ["groups", "query_id"])
tool("population_setop", "union | intersection | difference of stored populations (difference = first minus the rest). Returns a new population.",
     {"op": {"type": "string", "enum": ["union", "intersection", "difference"]}, "population_ids": {"type": "array", "items": {"type": "string"}},
      "query_id": {"type": "string"}, "query_version": {"type": "string"}, "label": {"type": "string"}}, ["op", "population_ids"])
tool("population_from_ids", "Store an explicit patent_id list as a population (e.g. the second-stage INCLUDE set).",
     {"patent_ids": {"type": "array", "items": {"type": "string"}}, "label": {"type": "string"}, "query_id": {"type": "string"}, "source": {"type": "string"}}, ["patent_ids"])
tool("population_overlap", "Pairwise overlap, Jaccard and unique contribution of 2-20 populations.", {"population_ids": {"type": "array", "items": {"type": "string"}}}, ["population_ids"])
tool("get_population", "Metadata, counts and per-query contributions of a stored population.", {"population_id": {"type": "string"}}, ["population_id"])
tool("population_sample", "Stratified / top / random sample (with title+abstract) from a stored population. n <= 300.",
     {"population_id": {"type": "string"}, "n": {"type": "integer"}, "mode": {"type": "string", "enum": ["top", "stratified", "random"]}}, ["population_id"])
tool("population_members", "Paged members of a population (patent_id, family_id, rank). with_text adds title/abstract; "
     "unscreened_in_version returns only members without a decision in that screening_result_version.",
     {"population_id": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}, "with_text": {"type": "boolean"},
      "include_claims": {"type": "boolean"}, "unscreened_in_version": {"type": "string"}}, ["population_id"])
tool("population_owners", "Family-deduplicated owner aggregation over a population: families, pai_in_population (sum of family CI), avg CI/TR/MC.",
     {"population_id": {"type": "string"}, "limit": {"type": "integer"}, "min_families": {"type": "integer"}, "active_only": {"type": "boolean"}}, ["population_id"])
tool("population_families", "Family-level rows (owner, year, CI/TR/MC, years_remaining, citations, member patents). order ci|rank|year.",
     {"population_id": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}, "order": {"type": "string", "enum": ["ci", "rank", "year"]}}, ["population_id"])
tool("population_cpc", "CPC subclass or group distribution of a population (with titles).",
     {"population_id": {"type": "string"}, "level": {"type": "string", "enum": ["subclass", "group"]}, "subclass": {"type": "string"}, "limit": {"type": "integer"}}, ["population_id"])
tool("population_years", "Grant-year distribution (families and patents) of a population.", {"population_id": {"type": "string"}}, ["population_id"])

# ── patents ──────────────────────────────────────────────────────────────────
tool("get_patent_text", "Title, abstract (+ optional claims) with family_id, CPC, owner, legal status for up to 200 patent_ids. "
     "claims_chars truncates each claims text (0 = full).",
     {"patent_ids": {"type": "array", "items": {"type": "string"}}, "include_claims": {"type": "boolean"}, "claims_chars": {"type": "integer"}}, ["patent_ids"])
tool("get_patent", "Full record of one patent: text, claims, family members, scores, citations, ownership transfers, legal status, CPC list.", {"patent_id": {"type": "string"}}, ["patent_id"])

# ── screening / classification / reading storage ─────────────────────────────
tool("submit_screening_decisions", "Write official screening decisions for a screening_result_version (upsert by patent_id). "
     "decision INCLUDE|EXCLUDE|HOLD|UNPROCESSED|FAILED; relation_type DIRECT|INFERRED|UNVERIFIED; relevance_level HIGH|MEDIUM|LOW.",
     {"screening_result_version": {"type": "string"}, "criteria_version": {"type": "string"}, "population_id": {"type": "string"},
      "stage": {"type": "string", "enum": ["first", "second", "rejudgment"]},
      "decisions": {"type": "array", "items": {"type": "object", "properties": {
          "patent_id": {"type": "string"}, "decision": {"type": "string"}, "relation_type": {"type": "string"},
          "relevance_level": {"type": "string"}, "target_candidate_ids": {"type": "array", "items": {"type": "string"}},
          "reason": {"type": "string"}, "source_fields": {"type": "array", "items": {"type": "string"}},
          "evidence": {"type": "object"}, "evidence_locator": {"type": "string"}, "hold_reason": {"type": "string"},
          "unresolved_issue": {"type": "string"}, "reading_question": {"type": "string"}}, "required": ["patent_id", "decision"]}}},
     ["screening_result_version", "decisions"])
tool("screening_counts", "Counts by decision / relation for a screening_result_version; with population_id also not_yet_processed.",
     {"screening_result_version": {"type": "string"}, "population_id": {"type": "string"}}, ["screening_result_version"])
tool("list_screening", "List decisions of a version, optionally by decision (e.g. HOLD) with reasons and reading questions.",
     {"screening_result_version": {"type": "string"}, "decision": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, ["screening_result_version"])
tool("submit_classifications", "Write custom taxonomy labels for a taxonomy_version (status CONFIRMED|PROVISIONAL|ON_HOLD|NOT_EVALUATED).",
     {"taxonomy_version": {"type": "string"}, "rows": {"type": "array", "items": {"type": "object", "properties": {
         "patent_id": {"type": "string"}, "classification_id": {"type": "string"}, "classification_status": {"type": "string"},
         "source_fields": {"type": "array", "items": {"type": "string"}}, "evidence": {"type": "object"}, "confidence": {"type": "string"}},
         "required": ["patent_id", "classification_id", "classification_status"]}}}, ["taxonomy_version", "rows"])
tool("list_classifications", "List classifications for a taxonomy_version with a per-class summary.",
     {"taxonomy_version": {"type": "string"}, "classification_id": {"type": "string"}, "limit": {"type": "integer"}}, ["taxonomy_version"])
tool("submit_readings", "Write per-publication reading results (technical_summary, ai_extracted_fields, evidence, problem_solution_relations, unresolved_issues, screening_recommendation).",
     {"reading_result_version": {"type": "string"}, "rows": {"type": "array", "items": {"type": "object", "properties": {
         "patent_id": {"type": "string"}, "operation_mode": {"type": "string"}, "reading_scope": {"type": "array", "items": {"type": "string"}},
         "technical_summary": {"type": "string"}, "ai_extracted_fields": {"type": "array", "items": {"type": "object"}},
         "evidence": {"type": "array", "items": {"type": "object"}}, "problem_solution_relations": {"type": "array", "items": {"type": "object"}},
         "unresolved_issues": {"type": "array", "items": {"type": "object"}}, "screening_recommendation": {"type": "object"}},
         "required": ["patent_id", "technical_summary"]}}}, ["reading_result_version", "rows"])
tool("list_readings", "List reading results of a reading_result_version (optionally for given patent_ids, comma-separated).",
     {"reading_result_version": {"type": "string"}, "patent_ids": {"type": "string"}, "limit": {"type": "integer"}}, ["reading_result_version"])
tool("store_metrics", "Store metric results (Appendix C.3) with score_version, aggregation_unit, population_id and provenance.",
     {"rows": {"type": "array", "items": {"type": "object"}}}, ["rows"])
tool("list_metrics", "List stored metric results.", {"metric_name": {"type": "string"}, "population_id": {"type": "string"}})

# ── external research (Sub_Agent_6 / 7) ──────────────────────────────────────
tool("web_fetch", "Fetch ONE whitelisted URL (government, regulator, registered official company domains) and return extracted text. "
     "Use offset to read further into a long page. Blocked domains return an error: do not retry them.",
     {"url": {"type": "string"}, "offset": {"type": "integer"}, "max_chars": {"type": "integer"}}, ["url"])
tool("pubmed_search", "Search PubMed (NCBI). Full PubMed syntax supported (MeSH, field tags, boolean). Returns PMID, title, journal, date, authors, pub types, DOI, abstract.",
     {"query": {"type": "string"}, "max_results": {"type": "integer"}, "date_from": {"type": "string", "description": "YYYY/MM/DD"}}, ["query"])
tool("store_external_facts", "Store normalized external facts (Appendix C.4): minimal quote, source, dates, information_state, patent_relation_status.",
     {"facts": {"type": "array", "items": {"type": "object", "properties": {
         "normalized_fact": {"type": "string"}, "source_title": {"type": "string"}, "publisher": {"type": "string"},
         "source_type": {"type": "string"}, "source_url": {"type": "string"}, "publication_date": {"type": "string"},
         "event_date": {"type": "string"}, "retrieval_date": {"type": "string"}, "relevant_section": {"type": "string"},
         "minimal_quote": {"type": "string"}, "ai_summary": {"type": "string"}, "information_state": {"type": "string"},
         "patent_relation_status": {"type": "string"}, "related_patent_ids": {"type": "array", "items": {"type": "string"}}},
         "required": ["normalized_fact"]}}}, ["facts"])
tool("list_external_facts", "List stored external facts (optionally by agent_role Sub_Agent_6 / Sub_Agent_7).", {"agent_role": {"type": "string"}, "limit": {"type": "integer"}})

# ── Sub Agent completion ─────────────────────────────────────────────────────
tool("submit_result", "Finish the task: the Common Return Envelope (section 17) plus role-specific output keys inside role_output. Call exactly once.",
     {"status": {"type": "string", "description": "Completed | Partially completed | Awaiting confirmation | Execution conditions missing | Failed"},
      "summary": {"type": "string"}, "completed_scope": {"type": "string"},
      "findings": {"type": "array", "items": {"type": "object"}}, "artifacts": {"type": "object"},
      "counts": {"type": "object"}, "open_questions": {"type": "array", "items": {"type": "string"}},
      "risks": {"type": "array", "items": {"type": "string"}}, "recommended_next_actions": {"type": "array", "items": {"type": "string"}},
      "version_updates": {"type": "object"}, "resume_point": {"type": "object"}, "role_output": {"type": "object"}},
     ["status", "summary"])

# ── Main Agent only ──────────────────────────────────────────────────────────
tool("run_sub_agent", "Invoke a specialist agent synchronously with a task (00_Common section 16 envelope). Returns its return envelope "
     "(summary, findings, artifacts, counts, open questions) and stores the full result as an artifact. Roles: Sub_Agent_1..7. "
     "operation_mode per the role prompt (e.g. PRELIMINARY_SEARCH_EXECUTION, FIRST_SCREENING_EXECUTION, DISCOVERY).",
     {"agent_role": {"type": "string"}, "operation_mode": {"type": "string"}, "purpose": {"type": "string"},
      "task_prompt": {"type": "string", "description": "Concrete instructions, inputs, completion criteria"},
      "inputs": {"type": "object"}, "approved_versions": {"type": "object"},
      "budget": {"type": "object", "description": "e.g. {max_tool_calls: 40, max_documents_to_review: 300}"},
      "model_profile": {"type": "string", "enum": ["FAST", "BALANCED", "DEEP_REASONING"]}}, ["agent_role", "operation_mode", "task_prompt"])
tool("record_approval", "Record the user's decision at a gate (R3/R5/R7/R9/R11): approve | revise | reject | hold | question, with the approval object and the user's words.",
     {"stage": {"type": "string"}, "decision": {"type": "string"}, "approval_object": {"type": "object"}, "user_text": {"type": "string"},
      "affected_versions": {"type": "object"}}, ["stage", "decision"])
tool("approve_version", "Mark a proposed version approved (supersedes the previously approved one of that type). Only after the user approved it.",
     {"version_type": {"type": "string"}, "version_id": {"type": "string"}}, ["version_type", "version_id"])
tool("set_stage", "Move the case to a stage. Forward moves are validated against approvals and approved versions; backward moves are always allowed. Returns the result or the blocking reasons.",
     {"stage": {"type": "string"}, "reason": {"type": "string"}}, ["stage"])
tool("update_case", "Update case title / objective / language or merge keys into the case state object (e.g. search_scope_mode, jurisdiction, pending_questions).",
     {"title": {"type": "string"}, "objective": {"type": "string"}, "language": {"type": "string"}, "state_merge": {"type": "object"}})
tool("register_web_domains", "Register official company domains (IR / press / product pages) the user approved for whitelisted web research in this case.",
     {"domains": {"type": "array", "items": {"type": "string"}}}, ["domains"])

ROLE_TOOLS = {
    "Sub_Agent_1": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version", "list_external_facts", "submit_result"],
    "Sub_Agent_2": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version", "get_version",
                    "resolve_cpc", "lookup_cpc_subclass", "search_cpc_groups", "get_cpc_group",
                    "search_count", "search_preview", "create_population", "population_setop", "population_overlap",
                    "get_population", "population_sample", "get_patent_text", "list_external_facts", "submit_result"],
    "Sub_Agent_3": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version", "get_version",
                    "create_population", "population_setop", "population_overlap", "population_from_ids", "get_population",
                    "population_sample", "population_members", "get_patent_text", "submit_screening_decisions",
                    "screening_counts", "list_screening", "submit_result"],
    "Sub_Agent_4": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version", "get_version",
                    "get_patent_text", "get_patent", "list_screening", "list_readings", "submit_readings",
                    "submit_classifications", "list_classifications", "submit_result"],
    "Sub_Agent_5": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version", "get_version",
                    "get_population", "population_from_ids", "population_setop", "population_owners", "population_families",
                    "population_cpc", "population_years",
                    "population_overlap", "screening_counts", "list_screening", "list_classifications", "list_readings",
                    "list_external_facts", "store_metrics", "list_metrics", "get_patent_text", "submit_result"],
    "Sub_Agent_6": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version",
                    "web_fetch", "store_external_facts", "list_external_facts", "population_owners", "submit_result"],
    "Sub_Agent_7": ["get_case_summary", "get_artifact", "list_artifacts", "store_artifact", "propose_version",
                    "pubmed_search", "web_fetch", "store_external_facts", "list_external_facts", "submit_result"],
    "Main_Agent": ["get_case_summary", "get_artifact", "list_artifacts", "list_versions", "get_version", "approve_version",
                   "record_approval", "set_stage", "update_case", "register_web_domains", "run_sub_agent",
                   "get_population", "screening_counts", "list_screening", "store_artifact"],
}


def specs_for(role):
    return [SPECS[n] for n in ROLE_TOOLS[role]]


def _int(v, default=None, lo=None, hi=None):
    try:
        v = int(v)
    except Exception:
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _search_spec(args):
    keys = list(SEARCH_SPEC_PROPS.keys())
    spec = {k: args[k] for k in keys if k in args and args[k] is not None}
    spec["groups"] = [[str(t) for t in (g or []) if str(t).strip()] for g in (spec.get("groups") or [])]
    spec["groups"] = [g for g in spec["groups"] if g]
    return spec


def execute(name, args, ctx):
    """Dispatch one tool call. Returns (result, is_error)."""
    api = ctx["api"]; case_id = ctx["case_id"]; args = args or {}
    try:
        if name == "get_case_summary":
            return api.case_summary(case_id), False
        if name == "get_artifact":
            return api.get_artifact(case_id, args["artifact_id"]), False
        if name == "list_artifacts":
            q = {k: v for k, v in {"artifact_type": args.get("artifact_type"), "limit": _int(args.get("limit"), 100, 1, 500)}.items() if v}
            return api.list_artifacts(case_id, **q), False
        if name == "store_artifact":
            r = api.create_artifact(case_id, artifact_type=args["artifact_type"], label=args.get("label"), stage=args.get("stage"),
                                    version_refs=args.get("version_refs"), content=args.get("content") or {},
                                    created_by_execution=ctx.get("execution_id"))
            return {"artifact_id": r["artifact_id"], "artifact_type": r["artifact_type"], "label": r.get("label")}, False
        if name == "propose_version":
            r = api.create_version(case_id, version_type=args["version_type"], version_id=args["version_id"],
                                   parent_version_id=args.get("parent_version_id"), content=args.get("content") or {},
                                   created_by_execution=ctx.get("execution_id"))
            return {k: r[k] for k in ("version_type", "version_id", "status", "parent_version_id")}, False
        if name == "list_versions":
            q = {k: v for k, v in {"version_type": args.get("version_type"), "status": args.get("status"),
                                   "include_content": args.get("include_content")}.items() if v is not None}
            return api.list_versions(case_id, **q), False
        if name == "get_version":
            return api.get_version(case_id, args["version_type"], args["version_id"]), False

        # CPC
        if name == "resolve_cpc":
            return ctx["cpc"].resolve(args["query"], max_codes=_int(args.get("max_codes"), 5, 1, 8),
                                      resolve_groups=bool(args.get("resolve_groups")), usage=ctx.get("usage")), False
        if name == "lookup_cpc_subclass":
            return api.cpc_subclass(args["code"]), False
        if name == "search_cpc_groups":
            q = {"q": args["q"], "limit": _int(args.get("limit"), 30, 1, 200)}
            if args.get("subclasses"):
                q["subclasses"] = args["subclasses"]
            return api.cpc_group_search(**q), False
        if name == "get_cpc_group":
            return api.cpc_group(args["code"]), False

        # search / populations
        if name == "search_count":
            return api.search_count(_search_spec(args)), False
        if name == "search_preview":
            spec = _search_spec(args)
            spec.update({"limit": _int(args.get("limit"), 50, 1, 200), "offset": _int(args.get("offset"), 0, 0),
                         "sample_mode": args.get("sample_mode") or "stratified",
                         "include_claims": bool(args.get("include_claims")), "claims_chars": _int(args.get("claims_chars"), 0, 0, 20000)})
            return api.search_preview(spec), False
        if name == "create_population":
            spec = _search_spec(args)
            spec.update({"case_id": case_id, "query_id": args.get("query_id"), "query_version": args.get("query_version"),
                         "label": args.get("label"), "created_by_execution": ctx.get("execution_id"),
                         "sample_limit": _int(args.get("sample_limit"), 10, 0, 100)})
            r = api.create_population(spec)
            r.pop("definition", None)
            return r, False
        if name == "population_setop":
            r = api.population_setop(op=args["op"], population_ids=args["population_ids"], case_id=case_id,
                                     query_id=args.get("query_id"), query_version=args.get("query_version"),
                                     label=args.get("label"), created_by_execution=ctx.get("execution_id"))
            r.pop("definition", None)
            return r, False
        if name == "population_from_ids":
            r = api.population_from_ids(patent_ids=args["patent_ids"], case_id=case_id, label=args.get("label"),
                                        query_id=args.get("query_id"), source=args.get("source"),
                                        created_by_execution=ctx.get("execution_id"))
            r.pop("definition", None)
            return r, False
        if name == "population_overlap":
            return api.population_overlap(args["population_ids"]), False
        if name == "get_population":
            r = api.get_population(args["population_id"]); r.pop("definition", None)
            return r, False
        if name == "population_sample":
            return api.population_sample(args["population_id"], n=_int(args.get("n"), 100, 1, 300), mode=args.get("mode") or "stratified"), False
        if name == "population_members":
            q = {"offset": _int(args.get("offset"), 0, 0), "limit": _int(args.get("limit"), 50, 1, 500),
                 "with_text": bool(args.get("with_text")), "include_claims": bool(args.get("include_claims"))}
            if args.get("unscreened_in_version"):
                q.update({"case_id": case_id, "unscreened_in_version": args["unscreened_in_version"]})
            return api.population_members(args["population_id"], **q), False
        if name == "population_owners":
            q = {"limit": _int(args.get("limit"), 50, 1, 500), "min_families": _int(args.get("min_families"), 1, 1)}
            if args.get("active_only") is not None:
                q["active_only"] = bool(args["active_only"])
            return api.population_owners(args["population_id"], **q), False
        if name == "population_families":
            return api.population_families(args["population_id"], offset=_int(args.get("offset"), 0, 0),
                                           limit=_int(args.get("limit"), 50, 1, 500), order=args.get("order") or "ci"), False
        if name == "population_cpc":
            q = {"level": args.get("level") or "subclass", "limit": _int(args.get("limit"), 30, 1, 500)}
            if args.get("subclass"):
                q["subclass"] = args["subclass"]
            return api.population_cpc(args["population_id"], **q), False
        if name == "population_years":
            return api.population_years(args["population_id"]), False

        # patents
        if name == "get_patent_text":
            ids = [str(p) for p in (args.get("patent_ids") or [])][:200]
            return api.patents_text(ids, bool(args.get("include_claims")), _int(args.get("claims_chars"), 0, 0, 50000)), False
        if name == "get_patent":
            return api.patent(str(args["patent_id"])), False

        # screening / classification / reading
        if name == "submit_screening_decisions":
            r = api.upsert_screening(case_id, screening_result_version=args["screening_result_version"],
                                     criteria_version=args.get("criteria_version"), population_id=args.get("population_id"),
                                     stage=args.get("stage"), processed_by_agent=ctx.get("agent_role"),
                                     execution_id=ctx.get("execution_id"), decisions=args["decisions"])
            return r, False
        if name == "screening_counts":
            q = {"screening_result_version": args["screening_result_version"]}
            if args.get("population_id"):
                q["population_id"] = args["population_id"]
            return api.screening_counts(case_id, **q), False
        if name == "list_screening":
            q = {"screening_result_version": args["screening_result_version"], "offset": _int(args.get("offset"), 0, 0),
                 "limit": _int(args.get("limit"), 100, 1, 2000)}
            if args.get("decision"):
                q["decision"] = args["decision"]
            return api.list_screening(case_id, **q), False
        if name == "submit_classifications":
            return api.upsert_classifications(case_id, taxonomy_version=args["taxonomy_version"], rows=args["rows"],
                                              processed_by_agent=ctx.get("agent_role"), execution_id=ctx.get("execution_id")), False
        if name == "list_classifications":
            q = {"taxonomy_version": args["taxonomy_version"], "limit": _int(args.get("limit"), 500, 1, 5000)}
            if args.get("classification_id"):
                q["classification_id"] = args["classification_id"]
            return api.list_classifications(case_id, **q), False
        if name == "submit_readings":
            return api.upsert_readings(case_id, reading_result_version=args["reading_result_version"], rows=args["rows"],
                                       execution_id=ctx.get("execution_id")), False
        if name == "list_readings":
            q = {"reading_result_version": args["reading_result_version"], "limit": _int(args.get("limit"), 100, 1, 1000)}
            if args.get("patent_ids"):
                q["patent_ids"] = args["patent_ids"]
            return api.list_readings(case_id, **q), False
        if name == "store_metrics":
            rows = args["rows"]
            for r in rows:
                r.setdefault("source_execution_id", ctx.get("execution_id"))
            return api.insert_metrics(case_id, rows), False
        if name == "list_metrics":
            q = {k: v for k, v in {"metric_name": args.get("metric_name"), "population_id": args.get("population_id")}.items() if v}
            return api.list_metrics(case_id, **q), False

        # external research
        if name == "web_fetch":
            r = web_tools.web_fetch(args["url"], extra_domains=ctx.get("extra_domains"),
                                    max_chars=_int(args.get("max_chars"), None, 1000, 60000), offset=_int(args.get("offset"), 0, 0))
            return r, bool(r.get("error"))
        if name == "pubmed_search":
            r = web_tools.pubmed_search(args["query"], _int(args.get("max_results"), 10, 1, 20), args.get("date_from"))
            return r, bool(r.get("error"))
        if name == "store_external_facts":
            facts = args["facts"]
            for f in facts:
                f.setdefault("agent_role", ctx.get("agent_role"))
                f.setdefault("execution_id", ctx.get("execution_id"))
                f.setdefault("allowed_usage_scope", "INTERNAL_ONLY")
            return api.insert_facts(case_id, facts), False
        if name == "list_external_facts":
            q = {k: v for k, v in {"agent_role": args.get("agent_role"), "limit": _int(args.get("limit"), 200, 1, 2000)}.items() if v}
            return api.list_facts(case_id, **q), False

        # Main Agent control tools are dispatched by callbacks supplied in ctx
        if name in ("run_sub_agent", "record_approval", "approve_version", "set_stage", "update_case", "register_web_domains"):
            cb = ctx.get("main_callbacks", {}).get(name)
            if not cb:
                return {"error": f"tool {name} is only available to the Main Agent"}, True
            return cb(args)

        return {"error": f"unknown tool {name}"}, True
    except KeyError as e:
        return {"error": f"missing required argument {e}"}, True
    except Exception as e:
        detail = getattr(e, "detail", None)
        return {"error": f"{type(e).__name__}: {detail if detail is not None else str(e)[:600]}"}, True
