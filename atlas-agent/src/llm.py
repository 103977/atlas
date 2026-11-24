"""
Bedrock Converse wrapper: model profiles, prompt caching, throttling retries, usage accounting.

Notes verified against this account on 2026-10-27:
  * cachePoint after the system blocks is honoured (cacheReadInputTokens on repeat calls)
  * Sonnet 4.6 needs additionalModelRequestFields {"thinking": {"type": "adaptive"}}
  * Opus 5.5 takes {"output_config": {"effort": ...}}; forced tool_choice is not used (400 on 5.5)
  * reasoningContent blocks must be passed back unchanged inside the assistant message
"""
import json
import logging
import random
import threading
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import config

log = logging.getLogger("atlas.llm")

_client = None


def client():
    global _client
    if _client is None:
        _client = boto3.client("bedrock-runtime", region_name=config.REGION,
                               config=Config(read_timeout=600, connect_timeout=10, retries={"max_attempts": 0}))
    return _client


RETRYABLE = {"ThrottlingException", "ServiceUnavailableException", "ModelNotReadyException",
             "InternalServerException", "ModelTimeoutException", "TooManyRequestsException"}


class Usage:
    """Accumulates token usage across calls (00_Common 11.1)."""

    def __init__(self):
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.calls = 0
        self.latency_ms = 0
        self.retries = 0
        self.by_model = {}
        self._lock = threading.Lock()   # batch ops call the model from several threads

    def add(self, model_id, usage, ms):
        i = usage.get("inputTokens", 0); o = usage.get("outputTokens", 0)
        cr = usage.get("cacheReadInputTokens", 0); cw = usage.get("cacheWriteInputTokens", 0)
        with self._lock:
            self.input_tokens += i; self.output_tokens += o
            self.cache_read_tokens += cr; self.cache_write_tokens += cw
            self.calls += 1; self.latency_ms += ms
            m = self.by_model.setdefault(model_id, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "calls": 0})
            m["input"] += i; m["output"] += o; m["cache_read"] += cr; m["cache_write"] += cw; m["calls"] += 1

    def merge(self, other: "Usage"):
        self.input_tokens += other.input_tokens; self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens; self.cache_write_tokens += other.cache_write_tokens
        self.calls += other.calls; self.latency_ms += other.latency_ms; self.retries += other.retries
        for k, v in other.by_model.items():
            m = self.by_model.setdefault(k, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "calls": 0})
            for kk in m:
                m[kk] += v[kk]

    def estimated_cost(self):
        if not config.PRICING:
            return None
        total = 0.0
        for model_id, m in self.by_model.items():
            p = config.PRICING.get(model_id)
            if not p:
                return None
            total += (m["input"] * p.get("input", 0) + m["output"] * p.get("output", 0)
                      + m["cache_read"] * p.get("cache_read", 0) + m["cache_write"] * p.get("cache_write", 0)) / 1e6
        return round(total, 6)

    def summary(self):
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens, "cache_write_tokens": self.cache_write_tokens,
                "total_tokens": self.input_tokens + self.output_tokens, "calls": self.calls,
                "latency_ms": self.latency_ms, "retries": self.retries, "estimated_cost": self.estimated_cost(),
                "by_model": self.by_model}


def tool_config(tools):
    if not tools:
        return None
    return {"tools": [{"toolSpec": {"name": t["name"], "description": t["description"],
                                    "inputSchema": {"json": t["input_schema"]}}} for t in tools]}


def converse(profile: str, system_blocks, messages, tools=None, usage: Usage = None,
             max_tokens: int = None, model_id: str = None, cache_system=True):
    """
    One Converse call. system_blocks: list of str (stable content first). Returns dict with
    content (list of blocks), stop_reason, usage, model_id.
    """
    prof = config.MODEL_PROFILES[profile]
    mid = model_id or prof["model_id"]
    system = [{"text": s} for s in system_blocks if s]
    if cache_system and system:
        system.append({"cachePoint": {"type": "default"}})
    kwargs = {
        "modelId": mid, "system": system, "messages": messages,
        "inferenceConfig": {"maxTokens": max_tokens or prof["max_tokens"]},
    }
    if prof.get("extra"):
        kwargs["additionalModelRequestFields"] = prof["extra"]
    tc = tool_config(tools)
    if tc:
        kwargs["toolConfig"] = tc

    last_err = None
    for attempt in range(7):
        t0 = time.time()
        try:
            resp = client().converse(**kwargs)
            ms = int((time.time() - t0) * 1000)
            if usage is not None:
                usage.add(mid, resp.get("usage", {}), ms)
            return {"content": resp["output"]["message"]["content"], "stop_reason": resp["stopReason"],
                    "usage": resp.get("usage", {}), "model_id": mid, "latency_ms": ms}
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            last_err = e
            if code in RETRYABLE and attempt < 6:
                delay = min(60, (2 ** attempt) + random.uniform(0, 1.5))
                log.warning("bedrock %s on %s, retry %d in %.1fs", code, mid, attempt + 1, delay)
                if usage is not None:
                    usage.retries += 1
                time.sleep(delay)
                continue
            raise
    raise last_err


def text_of(content):
    return "\n".join(b["text"] for b in content if "text" in b).strip()


def tool_uses(content):
    return [b["toolUse"] for b in content if "toolUse" in b]


def tool_result_block(tool_use_id, result, is_error=False, max_chars=None):
    """Build a Converse toolResult block from a Python object (JSON-serialised, truncated if needed)."""
    max_chars = max_chars or config.LIMITS["tool_result_max_chars"]
    if isinstance(result, str):
        s = result
    else:
        s = json.dumps(result, ensure_ascii=False, default=str)
    truncated = False
    if len(s) > max_chars:
        s = s[:max_chars] + f"\n...[truncated: {len(s) - max_chars} more chars; narrow the request]"
        truncated = True
    block = {"toolResult": {"toolUseId": tool_use_id, "content": [{"text": s}]}}
    if is_error:
        block["toolResult"]["status"] = "error"
    return block, truncated
