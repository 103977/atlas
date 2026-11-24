"""
Generic agentic runner for the seven Sub Agents.

system  = 00_Common + runtime addendum (stable, cached)  |  role prompt (stable, cached)
user    = task envelope (section 16)
loop    = model -> tool calls -> results ... until submit_result (section 17) or a stop condition
Stop conditions enforced in code: retry policy (00_Common section 11), tool-call / turn budget,
Lambda time guard. Every run is recorded as an execution with token usage.
"""
import json
import logging
import os
import time

import config
import llm
import tools as T

log = logging.getLogger("atlas.runner")

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(HERE, "prompts")

ROLE_FILES = {
    "Main_Agent": "01_main_agent_prompt.md",
    "Sub_Agent_1": "02_sub_agent_1_prompt.md",
    "Sub_Agent_2": "03_sub_agent_2_prompt.md",
    "Sub_Agent_3": "04_sub_agent_3_prompt.md",
    "Sub_Agent_4": "05_sub_agent_4_prompt.md",
    "Sub_Agent_5": "06_sub_agent_5_prompt.md",
    "Sub_Agent_6": "07_sub_agent_6_prompt.md",
    "Sub_Agent_7": "08_sub_agent_7_prompt.md",
}

STATUS_MAP = {
    "completed": "completed", "partially completed": "partially_completed",
    "awaiting confirmation": "awaiting_confirmation", "execution conditions missing": "conditions_missing",
    "failed": "failed",
}

_cache = {}


def load_prompt(name):
    if name not in _cache:
        with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
            _cache[name] = f.read()
    return _cache[name]


def common_block():
    return load_prompt("00_common_prompt.md") + "\n\n" + load_prompt("10_runtime_addendum.md")


def role_block(role):
    return load_prompt(ROLE_FILES[role])


def exec_status(envelope_status: str):
    s = (envelope_status or "").strip().lower()
    for k, v in STATUS_MAP.items():
        if s.startswith(k):
            return v
    return "completed" if s else "failed"


class ToolErrorTracker:
    """00_Common section 11 retry / stop policy."""

    def __init__(self):
        self.consecutive = 0
        self.total = 0
        self.same = {}
        self.stop_reason = None

    def record(self, name, error_text):
        self.consecutive += 1
        self.total += 1
        key = (name, (error_text or "")[:120])
        self.same[key] = self.same.get(key, 0) + 1
        p = config.RETRY_POLICY
        if self.same[key] > p["max_same_error_repeats"]:
            self.stop_reason = f"same error repeated {self.same[key]}x on {name}: {error_text[:160]}"
        elif self.consecutive >= p["max_consecutive_errors_per_agent"]:
            self.stop_reason = f"{self.consecutive} consecutive tool errors"
        elif self.total >= p["max_total_errors_per_agent_execution"]:
            self.stop_reason = f"{self.total} total tool errors in this execution"
        return self.stop_reason

    def success(self):
        self.consecutive = 0


def run_sub_agent(role, api, case_id, cpc, task: dict, time_left_ms, profile=None, extra_domains=None,
                  budget: dict = None, parent_execution_id=None):
    """
    task: section-16 envelope fields (task_id, operation_mode, purpose, current_stage, approved_versions,
          input_scope, inputs, completion_criteria, escalation_criteria, required_output).
    Returns dict: result (section-17 envelope), execution_id, usage, turns, tool_calls, stop_reason.
    """
    profile = profile or config.AGENT_PROFILES.get(role, "BALANCED")
    budget = budget or {}
    max_tool_calls = int(budget.get("max_tool_calls") or config.LIMITS["max_tool_calls_per_agent"])
    max_turns = int(budget.get("max_turns") or config.LIMITS["max_turns_per_agent"])
    usage = llm.Usage()
    tool_specs = T.specs_for(role)
    task = dict(task)
    task.setdefault("agent_role", role)
    task.setdefault("case_id", case_id)
    task["available_tools"] = [t["name"] for t in tool_specs]
    task.setdefault("budget", {"max_tool_calls": max_tool_calls, "max_turns": max_turns, **{k: v for k, v in budget.items() if k not in ("max_tool_calls", "max_turns")}})

    ex = api.start_execution(case_id, task_id=task.get("task_id"), agent_role=role, operation_mode=task.get("operation_mode"),
                             model_profile=profile, model_id=config.MODEL_PROFILES[profile]["model_id"],
                             prompt_version=config.PROMPT_VERSION, task=task)
    execution_id = ex["execution_id"]
    ctx = {"api": api, "case_id": case_id, "execution_id": execution_id, "agent_role": role, "usage": usage,
           "cpc": cpc, "extra_domains": extra_domains or []}

    system = [common_block(), role_block(role)]
    messages = [{"role": "user", "content": [{"text":
        "Task envelope (00_Common section 16):\n```json\n" + json.dumps(task, ensure_ascii=False, indent=1, default=str) +
        "\n```\nExecute the task with your tools. Do not address the user. Finish by calling submit_result exactly once."}]}]

    tracker = ToolErrorTracker()
    result, stop_reason, nudges, tool_calls, turns = None, None, 0, 0, 0
    forced_final = False
    t_start = time.time()

    while turns < max_turns and result is None:
        turns += 1
        try:
            resp = llm.converse(profile, system, messages, tools=tool_specs, usage=usage)
        except Exception as e:
            stop_reason = f"model call failed: {type(e).__name__}: {str(e)[:300]}"
            break
        content = resp["content"]
        messages.append({"role": "assistant", "content": content})
        uses = llm.tool_uses(content)

        if not uses:
            if resp["stop_reason"] == "max_tokens":
                messages.append({"role": "user", "content": [{"text": "Your previous output was cut off at max_tokens. Continue concisely and finish with submit_result."}]})
                continue
            nudges += 1
            if nudges > 2 or forced_final:
                stop_reason = "model ended without submit_result"
                break
            messages.append({"role": "user", "content": [{"text": "You have not called submit_result. Call it now with the return envelope (status first)."}]})
            continue

        results_blocks = []
        for u in uses:
            name, args, uid = u["name"], u.get("input") or {}, u["toolUseId"]
            if name == "submit_result":
                result = args
                results_blocks.append(llm.tool_result_block(uid, {"ok": True, "recorded": True})[0])
                continue
            if tool_calls >= max_tool_calls:
                results_blocks.append(llm.tool_result_block(uid, {"error": f"tool-call budget ({max_tool_calls}) exhausted; call submit_result now with Partially completed and a resume_point"}, is_error=True)[0])
                forced_final = True
                continue
            tool_calls += 1
            t0 = time.time()
            out, is_err = T.execute(name, args, ctx)
            ms = int((time.time() - t0) * 1000)
            log.info("[%s] tool %s %s in %dms", role, name, "ERROR" if is_err else "ok", ms)
            if is_err:
                sr = tracker.record(name, str(out.get("error") if isinstance(out, dict) else out))
                if sr:
                    out = {**(out if isinstance(out, dict) else {"error": out}),
                           "stop_policy": f"STOP: {sr}. Do not retry. Call submit_result with status Failed or Partially completed, the actual last error, and a resume_point."}
                    forced_final = True
            else:
                tracker.success()
            block, _ = llm.tool_result_block(uid, out, is_error=is_err)
            results_blocks.append(block)

        messages.append({"role": "user", "content": results_blocks})

        # time guard: leave room for one final turn + persistence
        if result is None and time_left_ms() < config.LIMITS["min_remaining_ms"] and not forced_final:
            messages.append({"role": "user", "content": [{"text": "TIME BUDGET NEARLY EXHAUSTED. Do not call any other tool. Call submit_result now with status 'Partially completed', completed_scope, and a precise resume_point."}]})
            forced_final = True
        if usage.input_tokens > config.LIMITS["max_input_tokens_per_execution"] and not forced_final:
            messages.append({"role": "user", "content": [{"text": "TOKEN BUDGET EXHAUSTED. Call submit_result now with status 'Partially completed' and a resume_point."}]})
            forced_final = True

    if result is None:
        last_text = llm.text_of(messages[-1]["content"]) if messages and messages[-1]["role"] == "assistant" else ""
        result = {"status": "Failed" if stop_reason and "failed" in stop_reason else "Partially completed",
                  "summary": f"Agent stopped without a formal result: {stop_reason or 'turn budget exhausted'}. Last model text: {last_text[:1500]}",
                  "resume_point": {"turns": turns, "tool_calls": tool_calls, "stop_reason": stop_reason or "turn budget exhausted"},
                  "synthesized_by_runtime": True}

    status = exec_status(result.get("status"))
    try:
        api.finish_execution(case_id, execution_id, status=status, input_tokens=usage.input_tokens,
                             output_tokens=usage.output_tokens, estimated_cost=usage.estimated_cost(),
                             latency_ms=int((time.time() - t_start) * 1000), retry_count=usage.retries,
                             error_count=tracker.total, stop_reason=stop_reason or ("submit_result" if not result.get("synthesized_by_runtime") else "runtime"),
                             error=(tracker.stop_reason or stop_reason), resume_point=result.get("resume_point"),
                             result_summary={"summary": (result.get("summary") or "")[:2000], "counts": result.get("counts"),
                                             "artifacts": result.get("artifacts"), "usage": usage.summary()})
    except Exception as e:
        log.warning("finish_execution failed: %s", e)
    return {"result": result, "execution_id": execution_id, "usage": usage.summary(), "turns": turns,
            "tool_calls": tool_calls, "tool_errors": tracker.total, "stop_reason": stop_reason}
