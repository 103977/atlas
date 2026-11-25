# atlas-agent

The Atlas multi-agent patent landscape workflow (spec: *Atlas Agent Orchestration Prompts v4.0*,
2026-10-15): one Main Agent and seven Sub Agents running on Amazon Bedrock, with the R1 to R13
stage machine, five user approval gates, versioning, evidence storage, and a verified CPC resolver.
It runs as its own Lambda beside `atlas-api-ipl` (data and state) and never touches API-IPL or the
Protégé stack.

| Item | Value |
|---|---|
| Lambda | `atlas-agent-ipl` (python3.12, 1024 MB, 900 s, no VPC, no third-party packages) |
| Role | `atlas-agent-ipl-role`: Bedrock invoke, invoke `atlas-api-ipl`, logs |
| Models (Japan inference profiles) | FAST = Claude Haiku 5.5, BALANCED = Claude Sonnet 4.6, DEEP_REASONING = Claude Opus 5.5 |
| Deploy | `bash deploy/deploy.sh` |
| Talk to it | `python chat.py "message"` (remembers the last case id in `.atlas_case`) |

## How it works

**One user turn = one Lambda invocation.** The payload is
`{"atlas_chat": {"user_id", "message", "case_id"?}}`. The Main Agent loads the case snapshot from
atlas-api (stage, approved and pending versions, approvals, populations, screening counts,
artifacts, token usage), a stage brief that says which transitions are allowed or blocked, and the
recent conversation. It then reasons with Claude Opus 5.5 and may call control tools:

| Tool | Effect |
|---|---|
| `run_sub_agent` | Runs a specialist synchronously (agentic loop or resumable batch) and stores the full result as an artifact |
| `record_approval` | Records the user's decision at a gate (R3, R5, R7, R9, R11) |
| `approve_version` | Marks a proposed version approved and supersedes the previous one |
| `set_stage` | Moves the case; forward moves are validated in code against gate approvals and required approved versions |
| `update_case`, `register_web_domains` | Case-level choices (search mode, jurisdiction) and user-approved company domains for web research |

Its final text is the reply. The conversation is persisted in the case state, so the next
invocation continues the same case.

**Sub Agents** run with the verbatim spec prompts (`src/prompts/00_common_prompt.md` plus the role
file) and a runtime addendum that answers Appendix D for this corpus: fields, operators, limits,
tool semantics. Each gets a section-16 task envelope and must finish by calling `submit_result`
with the section-17 return envelope. The runner enforces the section-11 retry and stop policy in
code (same error twice, three consecutive errors, five total), tool-call and turn budgets, a token
budget, and a Lambda time guard that forces a "Partially completed" result with a resume point
before the function would time out. Every run is an execution record with tokens, latency,
retries, stop reason, and resume point.

**Two modes of Sub Agent execution:**

- *Agentic* (Sub Agents 1, 2, 5, 6, 7, and the trial / quality modes of 3 and 4): the model drives
  the tools itself.
- *Batch* (Sub Agent 3 `FIRST_SCREENING_EXECUTION`, `SECOND_SCREENING`, `REJUDGMENT`; Sub Agent 4
  `CLASSIFICATION_READING`, `DETAILED_TECHNICAL_READING`): code loops over the population in batches
  of 20 records (4 for reading with claims), one structured model call per batch, results written
  immediately through atlas-api. Already-decided records are skipped, so a run cut off by time
  resumes by re-running the same mode.

**CPC resolving** (`resolve_cpc`): a classification specialist model receives the complete official
subclass list with corpus counts (cached in the prompt) and proposes codes, a breadth opinion and
candidate search terms. Every code is verified against the reference table and annotated with the
official title, corpus share and a measured breadth label. For group level, candidates are
retrieved from the 254,000-group hierarchy by title similarity inside the verified subclasses, the
model selects the relevant ones, and each selection is verified again with its full title path.
Unverified codes are returned separately and the addendum forbids using them.

**Workflow guard** (`stage_rules.py`): R1 → R2 → R3 → (R4A) → R4B → R5 → R6 → R7 → R8 → R9 → R10 →
R11 → (R12) → R13 → DONE. Entering R4B needs an approved `scope_version` and a recorded R3
approval; R6 needs approved strategy, query and criteria versions plus the R5 approval; R10 needs
the screening result and taxonomy versions plus R9; and so on. Backward moves are always allowed.

## Front-end integration (WebSocket)

The agent is wired into the existing Protégé WebSocket API (`protege-ws`, Cognito-authorised at
`$connect`) through three new routes served by `atlas-ws-router-ipl`. Existing routes and Lambdas
are untouched. Deploy with `bash ws_router/deploy.sh`.

| Client sends (`action`) | What happens | Events the client receives |
|---|---|---|
| `atlaschat {query, caseId?}` | Router enqueues to SQS `atlas-agent-queue`; `atlas-agent-ipl` consumes it (batch 1, up to 4 concurrent) and runs the turn | `conversation {caseId}`, `tool_running / tool_done` per Sub Agent and tool, `text` (final reply), `done {stage}` or `error` |
| `atlascases` | Router lists the user's cases from atlas-api | `atlas_cases {cases:[{caseId,title,stage,updatedAt}]}` |
| `atlashistory {caseId}` | Router returns the saved conversation of a case | `atlas_history {caseId, stage, messages}` |

The SQS path removes the 29-second WebSocket integration limit and the proxy problem: the client
holds only the socket, and the agent posts to the connection whenever it has progress. Queue
visibility timeout is 960 s and `maxReceiveCount` is 1, so a turn is never run twice.

The `atlas-main` front end (Vite + React) has a **Quick chat / Atlas workflow** switch in the
sidebar. Quick chat is the original single-agent Protégé assistant; Atlas workflow lists cases
with their stage, replays case history, and sends `atlaschat`. Approval answers are just
messages ("A", "continue", or a correction).

## Capabilities

- Scope structuring with target candidates, boundaries, population breadth options and a
  provisional taxonomy (Sub Agent 1).
- Term expansion, verified CPC candidates at subclass and group level, group-level AND / OR
  branch design, per-term and per-group hit counts, stratified 100-record preliminary review,
  branch precision and overlap evaluation, stored populations per branch, three full-search modes
  (Sub Agent 2).
- Full population formation with set operations, first-stage screening on title and abstract and
  second-stage screening with claims, official INCLUDE / EXCLUDE / HOLD decisions with evidence,
  hold reasons and reading questions, counts that separate stored, screened and unprocessed
  (Sub Agent 3).
- Patent reading with AI-extracted PROBLEM / SOLUTION / TECHNICAL_EFFECT / BACKGROUND fields,
  claim-level evidence, problem-solution relations, custom taxonomy labelling with status, taxonomy
  change proposals (Sub Agent 4).
- Integrated analysis over family-deduplicated populations: owner rankings with PAI within the
  population, family metrics, CPC and year distributions, metric results with score version and
  provenance (Sub Agent 5).
- Whitelisted web research for company, regulatory and literature facts with minimal-quote
  storage; PubMed search (Sub Agents 6 and 7).
- Full traceability: versions, approvals, executions with token usage, artifacts for every Sub
  Agent result, all in Postgres through atlas-api.

## Limitations

- **Synchronous turns, 15-minute ceiling.** A user turn that runs a long Sub Agent can take several
  minutes and cannot exceed Lambda's limit. Large screening or reading jobs return "Partially
  completed" and resume on "continue". There is no background continuation or push notification
  yet; a WebSocket front end would need the Protégé queue pattern added in front of this function.
- **No streaming.** The spec's "short plan before execution" is shown at the top of the reply after
  the fact, not before.
- **At most two Sub Agents per turn** by prompt rule, to stay inside the time limit.
- **Model behaviour is probabilistic.** The stage machine, approvals and retry policy are enforced
  in code, but the quality of scope structuring, term expansion and screening is the model's. Use
  the stored evidence and counts to audit it; nothing is auto-approved.
- **Corpus limits** are those of atlas-api: US grants only, title/abstract/claims, no description or
  figures, CPC only (no IPC), claims as one text, no proximity distance, English stemming.
- **Web research has no search engine.** Sub Agents 6 and 7 can fetch only known URLs on
  whitelisted domains (government, regulators, registered company domains) and query PubMed.
  PDFs are not parsed. Company research therefore depends on URLs the user provides or the agent
  can construct.
- **Cost tracking** reports tokens per execution; dollar cost stays null unless
  `ATLAS_PRICING_JSON` is set with per-model rates.
- **Single-user semantics.** The case has a `user_id`, but nothing stops a second caller from
  continuing someone else's case. Authentication belongs in the front end or an API layer.
- **No concurrency control.** Two simultaneous turns on the same case can overwrite each other's
  conversation state.
- **Entry points are direct invoke and the WebSocket/SQS path.** There is no plain HTTP endpoint
  for the agent (a sync HTTP call would hit the 30-second gateway limit).
- **One turn per case at a time.** If a user sends a second message while a long turn is running,
  both run and the later one can overwrite the conversation state. The front end disables the
  composer while a send is pending, but nothing enforces this server-side yet.

## Files

```
src/lambda_function.py   entry point (atlas_chat, atlas_admin)
src/main_agent.py        Main Agent turn, control-tool callbacks, conversation persistence
src/agent_runner.py      generic Sub Agent loop, retry policy, budgets, execution records
src/batch_ops.py         resumable screening and reading batches
src/cpc_resolver.py      propose -> verify -> group retrieval -> select -> verify
src/tools.py             46 tool specs and dispatcher (thin wrappers around atlas-api)
src/stage_rules.py       R1-R13 transitions, gates, entry requirements
src/web_tools.py         whitelist fetch, HTML to text, PubMed E-utilities
src/llm.py               Bedrock Converse wrapper, caching, retries, usage
src/atlas_client.py      atlas-api client (direct Lambda invoke)
src/config.py            model profiles, budgets, allowlist
src/prompts/             00-08 verbatim spec prompts, 90-93 appendices, 10/11 runtime addenda
chat.py                  terminal client
deploy/deploy.sh         role + Lambda deployment
```
