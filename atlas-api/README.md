# atlas-api

Data, population, and case-state API for the Atlas multi-agent patent landscape workflow
(Otsuka Holdings IPL). Runs as its own Lambda beside the existing `API-IPL` function, on the
same Postgres database (`ipl-db-1`), and only adds `atlas_*` tables. It never modifies the
existing tables or the existing Lambda.

| Item | Value |
|---|---|
| Region | ap-northeast-1 |
| Lambda | `atlas-api-ipl` (python3.12, 2048 MB, 900 s, layer `ipl-api-deps:6`, VPC same as API-IPL) |
| HTTP API | `atlas-api`, `https://i16n0xuzf7.execute-api.ap-northeast-1.amazonaws.com` |
| Auth | header `x-api-key`, value in SSM SecureString `/atlas/api_key` |
| IAM role | `atlas-api-ipl-role` (basic execution + VPC access) |
| OpenAPI | `GET /openapi.json`, interactive docs at `GET /docs` |

## Deploy

```bash
bash deploy/deploy.sh            # build zip, create/update Lambda + HTTP API
bash deploy/deploy.sh migrate    # ...and run schema migration + CPC title load (idempotent)
```

The script copies `DB_HOST / DB_PORT / DB_USER / DB_PASS / DB_NAME` from the `API-IPL` Lambda
configuration at deploy time, so no credentials live in this folder.

## Admin actions (direct Lambda invoke only, never via HTTP)

```bash
aws lambda invoke --function-name atlas-api-ipl --cli-binary-format raw-in-base64-out \
  --payload '{"atlas_admin":"migrate"}' out.json
```

| Action | What it does |
|---|---|
| `migrate` | `CREATE TABLE IF NOT EXISTS` for all `atlas_*` tables. No DROP, no DELETE. |
| `schema_status` | List `atlas_*` tables with sizes |
| `load_cpc_titles` | Upsert 683 CPC subclass titles from `data/cpc_subclasses.txt` |
| `refresh_cpc_stats` | Recompute patent and family counts per subclass (about 1 minute) |

## Direct invoke for long operations

API Gateway cuts connections at 30 s. Population builds and set operations on large sets can
run longer, so agent code should invoke the Lambda directly for those:

```json
{"atlas_http": {"method": "POST", "path": "/populations", "body": {...}, "query": {...}}}
```

The response is `{"statusCode": 200, "body": {...parsed JSON...}}`. The API key is injected
automatically because a direct invoke is already IAM-authorised.

Timeouts: ordinary queries run with a 25 s database statement timeout (below the 30 s gateway
limit) so an over-broad search returns `400 {"detail": "... statement timeout"}` instead of a
bare 503. Population builds and set operations raise the timeout to 840 s for their own
statements, so they should be called by direct invoke when the set may be large. Searches whose
terms are all stop words are rejected up front with a 400.

## Endpoints

### Search (preliminary, nothing stored) — Sub_Agent_2
| Method | Path | Purpose |
|---|---|---|
| POST | `/search/preview` | Ranked, stratified, or random sample with per-hit matched fields and matched terms |
| POST | `/search/count` | Total hits plus per-term and per-group contribution counts in one scan |

Request body (`SearchSpec`):
```json
{
  "groups": [["endometriosis", "adenomyosis"], ["GnRH antagonist", "elagolix", "relugolix"]],
  "exclude": [],
  "fields": ["title_abstract", "claims"],
  "cpc_subclasses": ["A61K", "A61P"],
  "cpc_groups": [],
  "grant_year_from": 2015, "grant_year_to": null,
  "legal_status": ["active"],
  "owner_keys": [],
  "within_population_id": null
}
```
Terms inside a group are OR'd, groups are AND'd, `exclude` is NOT'd. Multi-word terms become
adjacency phrases, a trailing `*` is a prefix match (`electrolyt*`). `fields` restricts matching
to title/abstract (tsvector weight A) or claims (weight B).

### Populations (permanent stored sets) — Sub_Agent_2 / 3 / 5
| Method | Path | Purpose |
|---|---|---|
| POST | `/populations` | Run a SearchSpec and store the full matching set with `family_id`, rank, score |
| POST | `/populations/setop` | `union`, `intersection`, `difference` of stored sets |
| POST | `/populations/from_ids` | Store an explicit id list (e.g. second-stage INCLUDE set) |
| POST | `/populations/overlap` | Pairwise overlap, Jaccard, and unique contribution across sets |
| GET | `/populations?case_id=` | List |
| GET | `/populations/{id}` | Metadata, counts, per-query contributions |
| GET | `/populations/{id}/members` | Paged members; `with_text`, `include_claims`; `case_id` + `unscreened_in_version` returns only unprocessed members |
| GET | `/populations/{id}/sample?n=100&mode=stratified` | Top / middle / bottom sample for preliminary review |
| GET | `/populations/{id}/owners` | Family-deduplicated entity aggregation: PAI within population, CI, TR, MC |
| GET | `/populations/{id}/families` | Family-level rows with scores, owner, year, member patents |
| GET | `/populations/{id}/cpc?level=subclass|group` | CPC distribution |
| GET | `/populations/{id}/years` | Grant-year distribution |

### CPC reference — Sub_Agent_2
| Method | Path | Purpose |
|---|---|---|
| GET | `/cpc/subclasses?q=battery` | Search by code prefix, title substring, or trigram similarity; returns counts and `breadth` (NARROW / MEDIUM / BROAD by corpus share) |
| GET | `/cpc/subclasses/{code}` | Title, counts, breadth, top groups |
| GET | `/cpc/groups?subclass=H01M&q=` | Groups under a subclass with official titles, level, parent and family counts |
| GET | `/cpc/groups/search?q=&subclasses=` | Trigram title search across all 253,487 groups (CPC scheme 2026.08) |
| GET | `/cpc/groups/{code}` | Group detail: title, full title path, ancestors, children, descendant count, corpus counts |
| POST | `/cpc/groups/expand` | Expand group codes to themselves plus all descendants |

Search filters on `cpc_groups` include descendant groups by default (`include_cpc_descendants: false` for exact match). Group titles come from the EPO/USPTO CPC title list bundled as `data/cpc_groups.tsv.gz`; reload with admin action `load_cpc_group_titles` after a scheme update.

### Patents — Sub_Agent_3 / 4
| Method | Path | Purpose |
|---|---|---|
| POST | `/patents/text` | Up to 200 ids: title, abstract, optional claims (truncatable), family_id, CPC, owner, legal status |
| GET | `/patents/text?patent_ids=` | Same, up to 50 ids |
| GET | `/patents/{patent_id}` | Full record incl. family members, scores, citations, ownership transfers, legal status |

### Cases and Appendix C storage — Main_Agent
| Method | Path | Purpose |
|---|---|---|
| POST / GET | `/cases` | Create / list |
| GET / PATCH | `/cases/{id}` | Read / update stage (`R1`..`R13`, `DONE`), status, state (`state_merge` for partial) |
| GET | `/cases/{id}/summary` | Turn-start review bundle: approved and pending versions, approvals, populations, screening counts, artifacts, usage |
| POST / GET | `/cases/{id}/versions` | Propose versions (14 spec version types) |
| POST | `/cases/{id}/versions/{type}/{vid}/approve` | Approve; supersedes the previously approved one |
| POST / GET | `/cases/{id}/approvals` | Record user decisions at gates R3 / R5 / R7 / R9 / R11 |
| POST / PATCH / GET | `/cases/{id}/executions` | Start and finish agent executions with tokens, cost, latency, retries, stop reason, resume point |
| POST / GET | `/cases/{id}/artifacts` | Versioned JSON artifacts: term dictionaries, query branches, taxonomy drafts, approval packages, analyses |
| POST / GET | `/cases/{id}/screening` | Bulk upsert INCLUDE / EXCLUDE / HOLD / UNPROCESSED / FAILED decisions with evidence (C.1) |
| GET | `/cases/{id}/screening/counts` | Counts by decision and relation type, plus not-yet-processed vs population |
| POST / GET | `/cases/{id}/classifications` | Custom taxonomy labels with status and evidence (C.2) |
| POST / GET | `/cases/{id}/readings` | Sub_Agent_4 reading output incl. AI-extracted fields |
| POST / GET | `/cases/{id}/metrics` | Metric results with score_version and provenance (C.3) |
| POST / GET | `/cases/{id}/external_facts` | Sub_Agent_6 / 7 facts, minimal quote only (C.4) |

## Tables added (all `atlas_*`)

`atlas_cpc_subclass`, `atlas_populations`, `atlas_population_members`, `atlas_cases`,
`atlas_versions`, `atlas_approvals`, `atlas_executions`, `atlas_artifacts`,
`atlas_screening_results`, `atlas_classification_results`, `atlas_reading_results`,
`atlas_metric_results`, `atlas_external_facts`. Definitions in `src/schema.sql`.

## Local checks

```bash
python -m venv .venv && .venv/Scripts/pip install fastapi==0.111.0 mangum==0.17.0 psycopg2-binary==2.9.9 pydantic==2.7.1
cd src && DB_HOST=x DB_USER=x DB_PASS=x ../.venv/Scripts/python -c "import lambda_function as l; print(len(l.app.openapi()['paths']), 'paths')"
```
