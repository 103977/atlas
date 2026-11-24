# Appendix A. Example Main-to-Sub-Agent Task
```yaml
task_id: CASE-001-R4B-001
case_id: CASE-001
agent_role: Sub_Agent_2
operation_mode: PRELIMINARY_SEARCH_EXECUTION
purpose: Conduct preliminary searches and prepare an approvable full-search plan
current_stage: R4B
approved_versions:
  scope_version: scope-v2
  external_discovery_version: ext-v1
input_scope:
  search_scope_mode: NOT_YET_SELECTED
  target_candidate_ids: [T1, T2]
  excluded_candidate_ids: [T4]
inputs:
  technical_structure: ...
  discovery_findings: ...
available_tools:
  - patent_search
  - classification_lookup
permissions:
  patent_search: execute
  external_web: deny
budget:
  max_tool_calls: 30
  max_documents_to_review: 700
completion_criteria:
  - review approximately 100 records for each major branch
  - create branches for every major target
  - document precision, noise, overlap, and unique contribution
  - prepare three full-search mode options
required_output:
  - preliminary_query_evaluations
  - query_branches
  - search_validation
  - search_scope_mode_options
  - screening_criteria_draft
  - approval_package
```
