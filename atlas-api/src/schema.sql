-- atlas-api schema. Idempotent: CREATE ... IF NOT EXISTS only. No DROP, no DELETE.
-- All Atlas tables are prefixed atlas_ and live next to the existing IPL tables.

-- ============================================================================
-- CPC reference (titles from the bundled subclass list; counts refreshed by admin job)
-- ============================================================================
CREATE TABLE IF NOT EXISTS atlas_cpc_subclass (
  cpc_subclass      text PRIMARY KEY,
  title             text NOT NULL,
  section           text,
  cpc_class         text,
  patent_count      bigint,
  family_count      bigint,
  stats_updated_at  timestamptz
);

-- CPC main groups and subgroups with hierarchy, from the EPO/USPTO CPC title list.
-- level 0 = main group (xx/00); parent/ancestors derived from the title list indentation.
CREATE TABLE IF NOT EXISTS atlas_cpc_group (
  cpc_group       text PRIMARY KEY,
  cpc_subclass    text NOT NULL,
  level           smallint NOT NULL,
  parent_group    text,
  ancestors       text[] NOT NULL DEFAULT '{}',
  title           text NOT NULL,
  scheme_version  text
);
CREATE INDEX IF NOT EXISTS idx_atlas_cpcg_subclass ON atlas_cpc_group (cpc_subclass, level);
CREATE INDEX IF NOT EXISTS idx_atlas_cpcg_parent ON atlas_cpc_group (parent_group);
CREATE INDEX IF NOT EXISTS idx_atlas_cpcg_ancestors ON atlas_cpc_group USING gin (ancestors);
CREATE INDEX IF NOT EXISTS idx_atlas_cpcg_title_trgm ON atlas_cpc_group USING gin (title gin_trgm_ops);

-- ============================================================================
-- Populations: permanent stored search sets (replaces the 24h patent_search_cache)
-- kind = search (FTS + filters) | setop (union/intersection/difference) | ids (explicit list)
-- ============================================================================
CREATE TABLE IF NOT EXISTS atlas_populations (
  population_id         text PRIMARY KEY,
  case_id               text,
  query_id              text,
  query_version         text,
  label                 text,
  kind                  text NOT NULL,
  definition            jsonb NOT NULL,
  tsquery_text          text,
  member_count          integer NOT NULL DEFAULT 0,
  family_count          integer NOT NULL DEFAULT 0,
  status                text NOT NULL DEFAULT 'building',
  error                 text,
  created_by_execution  text,
  created_at            timestamptz NOT NULL DEFAULT now(),
  completed_at          timestamptz
);
CREATE INDEX IF NOT EXISTS idx_atlas_pop_case ON atlas_populations (case_id);

CREATE TABLE IF NOT EXISTS atlas_population_members (
  population_id     text NOT NULL REFERENCES atlas_populations (population_id),
  patent_id         text NOT NULL,
  family_id         bigint,
  rank              integer,
  score             real,
  source_query_ids  text[],
  PRIMARY KEY (population_id, patent_id)
);
CREATE INDEX IF NOT EXISTS idx_atlas_pm_patent ON atlas_population_members (patent_id);
CREATE INDEX IF NOT EXISTS idx_atlas_pm_pop_family ON atlas_population_members (population_id, family_id);
CREATE INDEX IF NOT EXISTS idx_atlas_pm_pop_rank ON atlas_population_members (population_id, rank);

-- ============================================================================
-- Case workflow state (01_Main_Agent: stages R1-R13, approvals, versions)
-- ============================================================================
CREATE TABLE IF NOT EXISTS atlas_cases (
  case_id        text PRIMARY KEY,
  workflow_id    text,
  user_id        text,
  title          text,
  objective      text,
  language       text,
  current_stage  text NOT NULL DEFAULT 'R1',
  status         text NOT NULL DEFAULT 'active',
  state          jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_atlas_cases_user ON atlas_cases (user_id, updated_at DESC);

-- One row per (case, version_type, version_id). version_type is one of the 14 spec
-- names: scope_version, search_strategy_version, query_version, screening_criteria_version,
-- taxonomy_version, screening_result_version, reading_policy_version, reading_result_version,
-- company_normalization_version, score_version, analysis_selection_version, analysis_version,
-- prompt_version, external_discovery_version.
CREATE TABLE IF NOT EXISTS atlas_versions (
  case_id               text NOT NULL,
  version_type          text NOT NULL,
  version_id            text NOT NULL,
  parent_version_id     text,
  status                text NOT NULL DEFAULT 'proposed',
  content               jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by_execution  text,
  approved_by           text,
  approved_at           timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (case_id, version_type, version_id)
);

CREATE TABLE IF NOT EXISTS atlas_approvals (
  approval_id        text PRIMARY KEY,
  case_id            text NOT NULL,
  stage              text NOT NULL,
  approval_object    jsonb NOT NULL DEFAULT '{}'::jsonb,
  decision           text NOT NULL,
  user_text          text,
  affected_versions  jsonb,
  user_id            text,
  created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_atlas_approvals_case ON atlas_approvals (case_id, created_at);

-- Every agent / tool execution (00_Common 11.1 request_metadata + usage)
CREATE TABLE IF NOT EXISTS atlas_executions (
  execution_id     text PRIMARY KEY,
  case_id          text,
  workflow_id      text,
  task_id          text,
  agent_role       text,
  operation_mode   text,
  model_profile    text,
  model_id         text,
  prompt_version   text,
  status           text NOT NULL DEFAULT 'running',
  started_at       timestamptz NOT NULL DEFAULT now(),
  ended_at         timestamptz,
  input_tokens     bigint,
  output_tokens    bigint,
  total_tokens     bigint,
  estimated_cost   numeric(12,6),
  latency_ms       bigint,
  retry_count      integer DEFAULT 0,
  error_count      integer DEFAULT 0,
  stop_reason      text,
  error            text,
  resume_point     jsonb,
  task             jsonb,
  result_summary   jsonb
);
CREATE INDEX IF NOT EXISTS idx_atlas_exec_case ON atlas_executions (case_id, started_at);

-- Generic versioned artifacts: term dictionaries, query branches, taxonomy drafts,
-- approval packages, analysis outputs, charts, etc.
CREATE TABLE IF NOT EXISTS atlas_artifacts (
  artifact_id           text PRIMARY KEY,
  case_id               text NOT NULL,
  artifact_type         text NOT NULL,
  label                 text,
  stage                 text,
  version_refs          jsonb,
  content               jsonb NOT NULL,
  created_by_execution  text,
  created_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_atlas_artifacts_case ON atlas_artifacts (case_id, artifact_type, created_at);

-- Appendix C.1 Screening Result (publication level)
CREATE TABLE IF NOT EXISTS atlas_screening_results (
  case_id                    text NOT NULL,
  screening_result_version   text NOT NULL,
  patent_id                  text NOT NULL,
  family_id                  bigint,
  population_id              text,
  stage                      text,
  decision                   text NOT NULL,
  relation_type              text,
  relevance_level            text,
  criteria_version           text,
  target_candidate_ids       text[],
  reason                     text,
  source_fields              text[],
  evidence                   jsonb,
  evidence_locator           text,
  hold_reason                text,
  unresolved_issue           text,
  reading_question           text,
  processed_by_agent         text,
  execution_id               text,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (case_id, screening_result_version, patent_id)
);
CREATE INDEX IF NOT EXISTS idx_atlas_screen_decision ON atlas_screening_results (case_id, screening_result_version, decision);

-- Appendix C.2 Classification Result
CREATE TABLE IF NOT EXISTS atlas_classification_results (
  case_id                text NOT NULL,
  taxonomy_version       text NOT NULL,
  patent_id              text NOT NULL,
  classification_id      text NOT NULL,
  family_id              bigint,
  classification_status  text NOT NULL,
  source_fields          text[],
  evidence               jsonb,
  confidence             text,
  processed_by_agent     text,
  execution_id           text,
  created_at             timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (case_id, taxonomy_version, patent_id, classification_id)
);

-- 05_Sub_Agent_4 reading output per publication
CREATE TABLE IF NOT EXISTS atlas_reading_results (
  case_id                     text NOT NULL,
  reading_result_version      text NOT NULL,
  patent_id                   text NOT NULL,
  family_id                   bigint,
  operation_mode              text,
  reading_scope               text[],
  technical_summary           text,
  ai_extracted_fields         jsonb,
  evidence                    jsonb,
  problem_solution_relations  jsonb,
  unresolved_issues           jsonb,
  screening_recommendation    jsonb,
  execution_id                text,
  created_at                  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (case_id, reading_result_version, patent_id)
);

-- Appendix C.3 Metric Result
CREATE TABLE IF NOT EXISTS atlas_metric_results (
  metric_id            text PRIMARY KEY,
  case_id              text NOT NULL,
  metric_name          text NOT NULL,
  display_name         text,
  value                numeric,
  unit                 text,
  aggregation_unit     text,
  entity_key           text,
  population_id        text,
  query_id             text,
  source_tool          text,
  source_execution_id  text,
  score_version        text,
  calculation_type     text,
  derived_from         jsonb,
  created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_atlas_metrics_case ON atlas_metric_results (case_id, metric_name);

-- Appendix C.4 External Fact (Sub_Agent_6 / Sub_Agent_7 output; minimal evidence only)
CREATE TABLE IF NOT EXISTS atlas_external_facts (
  fact_id                 text PRIMARY KEY,
  case_id                 text NOT NULL,
  agent_role              text,
  normalized_fact         text NOT NULL,
  source_title            text,
  publisher               text,
  source_type             text,
  source_url              text,
  publication_date        date,
  event_date              date,
  retrieval_date          date,
  relevant_section        text,
  minimal_quote           text,
  ai_summary              text,
  information_state       text,
  patent_relation_status  text,
  related_patent_ids      text[],
  allowed_usage_scope     text NOT NULL DEFAULT 'INTERNAL_ONLY',
  execution_id            text,
  created_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_atlas_facts_case ON atlas_external_facts (case_id, created_at);
