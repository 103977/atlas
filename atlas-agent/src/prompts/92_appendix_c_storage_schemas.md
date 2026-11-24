# Appendix C. Recommended Storage Schemas
## C.1 Screening Result
```yaml
patent_id:
screening_result_version:
decision: INCLUDE | EXCLUDE | HOLD
relation_type: DIRECT | INFERRED | UNVERIFIED
criteria_version:
reason:
source_fields:
evidence:
processed_by_agent:
execution_id:
```
## C.2 Classification Result
```yaml
patent_id:
family_id:
taxonomy_version:
classification_id:
classification_status: CONFIRMED | PROVISIONAL | ON_HOLD | NOT_EVALUATED
source_fields:
evidence:
confidence:
processed_by_agent:
execution_id:
```
## C.3 Metric Result
```yaml
metric_name:
display_name:
value:
unit:
aggregation_unit:
population_id:
search_id:
query_id:
source_tool:
source_execution_id:
score_version:
calculation_type: STORED | DERIVED
derived_from:
```
## C.4 External Fact
```yaml
external_fact:
  fact_id:
  normalized_fact:
  source_title:
  publisher:
  source_url:
  publication_date:
  event_date:
  retrieval_date:
  relevant_section:
  minimal_quote:
  ai_summary:
  information_state:
  patent_relation_status:
  allowed_usage_scope: INTERNAL_ONLY
```
