"""Runtime configuration for atlas-agent. Everything overridable by environment variables."""
import json
import os

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
ATLAS_API_FUNCTION = os.environ.get("ATLAS_API_FUNCTION", "atlas-api-ipl")
SELF_FUNCTION = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "atlas-agent-ipl")
PROMPT_VERSION = os.environ.get("PROMPT_VERSION", "atlas-v4.0-en-2026-10-15")

# ── Model profiles (01_Main_Agent section 2.2). Profile -> Bedrock model, never hard-coded in prompts.
MODEL_PROFILES = {
    "FAST": {
        "model_id": os.environ.get("MODEL_FAST", "jp.anthropic.claude-haiku-5-5"),
        "extra": {},                                   # adaptive thinking is on by default
        "max_tokens": int(os.environ.get("MAX_TOKENS_FAST", "8000")),
    },
    "BALANCED": {
        "model_id": os.environ.get("MODEL_BALANCED", "jp.anthropic.claude-sonnet-4-6"),
        "extra": {"thinking": {"type": "adaptive"}},   # 4.6 needs adaptive set explicitly
        "max_tokens": int(os.environ.get("MAX_TOKENS_BALANCED", "16000")),
    },
    "DEEP_REASONING": {
        "model_id": os.environ.get("MODEL_DEEP", "jp.anthropic.claude-opus-5-5"),
        "extra": {"output_config": {"effort": os.environ.get("DEEP_EFFORT", "high")}},  # 5.5 default is medium
        "max_tokens": int(os.environ.get("MAX_TOKENS_DEEP", "16000")),
    },
    # Structured extraction in batches (screening / reading): same Sonnet model, thinking off so the
    # whole output budget goes to the structured tool call. Verified 2026-11-25: with adaptive
    # thinking on, two patents exhausted 16k output tokens and the tool call was truncated.
    "EXTRACTION": {
        "model_id": os.environ.get("MODEL_EXTRACTION", os.environ.get("MODEL_BALANCED", "jp.anthropic.claude-sonnet-4-6")),
        "extra": {},
        "max_tokens": int(os.environ.get("MAX_TOKENS_EXTRACTION", "24000")),
    },
}

# Default profile per agent role (01_Main_Agent 2.2 guidance). Task prompts may override.
AGENT_PROFILES = {
    "Main_Agent": "DEEP_REASONING",
    "Sub_Agent_1": "BALANCED",
    "Sub_Agent_2": "DEEP_REASONING",
    "Sub_Agent_3": "BALANCED",
    "Sub_Agent_4": "BALANCED",
    "Sub_Agent_5": "DEEP_REASONING",
    "Sub_Agent_6": "BALANCED",
    "Sub_Agent_7": "BALANCED",
    "CPC_Resolver": "BALANCED",
    "Screening_Batch": "EXTRACTION",
    "Reading_Batch": "EXTRACTION",
}
for _k, _v in list(os.environ.items()):
    if _k.startswith("PROFILE_") and _v in MODEL_PROFILES:
        AGENT_PROFILES[_k[len("PROFILE_"):]] = _v

# ── 00_Common section 11 retry policy (enforced in code, not by the model)
RETRY_POLICY = {
    "max_attempts_per_tool_call": 3,
    "max_same_error_repeats": 2,
    "max_consecutive_errors_per_agent": 3,
    "max_total_errors_per_agent_execution": 5,
    "max_agent_restarts": 1,
}

LIMITS = {
    "max_turns_per_agent": int(os.environ.get("MAX_TURNS_PER_AGENT", "40")),
    "max_tool_calls_per_agent": int(os.environ.get("MAX_TOOL_CALLS_PER_AGENT", "80")),
    "max_input_tokens_per_execution": int(os.environ.get("MAX_INPUT_TOKENS_PER_EXECUTION", "2000000")),
    "min_remaining_ms": int(os.environ.get("MIN_REMAINING_MS", "90000")),   # stop gracefully before Lambda timeout
    "tool_result_max_chars": int(os.environ.get("TOOL_RESULT_MAX_CHARS", "60000")),
    "screening_batch_size": int(os.environ.get("SCREENING_BATCH_SIZE", "12")),
    "reading_batch_size": int(os.environ.get("READING_BATCH_SIZE", "2")),
    "batch_concurrency": int(os.environ.get("BATCH_CONCURRENCY", "4")),   # parallel model calls per batch group
    "conversation_turns_kept": int(os.environ.get("CONVERSATION_TURNS_KEPT", "30")),
    "web_fetch_max_chars": int(os.environ.get("WEB_FETCH_MAX_CHARS", "20000")),
}

# ── 00_Common 11.3 web whitelist. Domains (suffix match). Case state may add per-case domains.
WEB_ALLOWLIST = [d.strip().lower() for d in os.environ.get(
    "WEB_ALLOWLIST",
    "fda.gov,accessdata.fda.gov,ema.europa.eu,pmda.go.jp,mhlw.go.jp,sec.gov,clinicaltrials.gov,"
    "pubmed.ncbi.nlm.nih.gov,ncbi.nlm.nih.gov,eutils.ncbi.nlm.nih.gov,uspto.gov,epo.org,jpo.go.jp,"
    "who.int,nih.gov,europa.eu,go.jp,gov"
).split(",") if d.strip()]
PUBMED_ENABLED = os.environ.get("PUBMED_ENABLED", "true").lower() == "true"
NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "")
NCBI_EMAIL = os.environ.get("NCBI_EMAIL", "")

# ── Optional pricing for estimated_cost (USD per 1M tokens). Leave unset -> cost stays null.
# Example: {"jp.anthropic.claude-sonnet-4-6": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}}
try:
    PRICING = json.loads(os.environ.get("ATLAS_PRICING_JSON", "{}"))
except Exception:
    PRICING = {}
