"""
Main Agent (01_Main_Agent): the only user-facing agent. One call = one user turn.

It receives the case snapshot + stage brief + recent conversation + the new message, may call
control tools (run_sub_agent, record_approval, approve_version, set_stage, ...) and returns text.
Stage transitions are validated by stage_rules; the model cannot skip a gate.
"""
import datetime as dt
import json
import logging
import time

import agent_runner as AR
import batch_ops as BO
import config
import llm
import stage_rules as SR
import tools as T
from cpc_resolver import CPCResolver

log = logging.getLogger("atlas.main")

BATCH_MODES = {
    ("Sub_Agent_3", "FIRST_SCREENING_EXECUTION"), ("Sub_Agent_3", "SECOND_SCREENING"), ("Sub_Agent_3", "REJUDGMENT"),
    ("Sub_Agent_4", "CLASSIFICATION_READING"), ("Sub_Agent_4", "DETAILED_TECHNICAL_READING"),
}


def _trim(obj, n=6000):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + f" ...[truncated {len(s) - n} chars; full content in the stored artifact]"


def _snapshot(summary, state):
    case = dict(summary["case"])
    case.pop("state", None)
    st = {k: v for k, v in (state or {}).items() if k not in ("conversation",)}
    return {
        "case": case, "case_state": st,
        "approved_versions": summary.get("approved_versions"),
        "pending_versions": summary.get("pending_versions"),
        "recent_approvals": (summary.get("recent_approvals") or [])[:8],
        "populations": summary.get("populations"),
        "screening_counts": summary.get("screening_counts"),
        "artifacts": [{k: a.get(k) for k in ("artifact_id", "artifact_type", "label", "stage", "created_at")}
                      for a in (summary.get("artifacts") or [])[:25]],
        "usage": summary.get("usage"),
    }


def _history_text(conv, max_chars=3500):
    out = []
    for t in conv:
        txt = (t.get("text") or "")
        if len(txt) > max_chars:
            txt = txt[:max_chars] + " ...[truncated]"
        runs = t.get("sub_agent_runs")
        out.append(f"[{t.get('role')} {t.get('ts', '')}] {txt}" + (f"\n  (sub agents run: {runs})" if runs else ""))
    return "\n\n".join(out) if out else "(no prior conversation)"


_ART_RE = __import__("re").compile(r"\bart_[0-9a-f]{20}\b")


def _version_text(api, case_id, vtype, vid, max_chars=24000):
    """Version content as text. Sub Agents often store only a pointer to an artifact in the version,
    so referenced artifacts (art_...) are fetched and appended."""
    if not vid:
        return "(not provided)"
    try:
        v = api.get_version(case_id, vtype, vid)
        content = v.get("content")
        text = json.dumps(content, ensure_ascii=False, indent=1)
        refs = list(dict.fromkeys(_ART_RE.findall(text)))[:4]
        for aid in refs:
            try:
                a = api.get_artifact(case_id, aid)
                text += f"\n\n### Referenced artifact {aid} ({a.get('artifact_type')}: {a.get('label')})\n"
                text += json.dumps(a.get("content"), ensure_ascii=False, indent=1)
            except Exception as e:
                text += f"\n\n### Referenced artifact {aid}: could not load ({e})"
        return text[:max_chars] + (f"\n...[truncated {len(text) - max_chars} chars]" if len(text) > max_chars else "")
    except Exception as e:
        return f"(could not load {vtype} {vid}: {e})"


def chat_turn(api, user_id, message, case_id=None, time_left_ms=lambda: 10 ** 9, language=None, progress=None):
    """progress: optional callable(event_dict) used by the WebSocket path to stream status to the client."""
    t_start = time.time()
    usage = llm.Usage()
    total_usage = llm.Usage()
    emit = progress or (lambda e: None)
    if not case_id:
        case = api.create_case(user_id=user_id, title=message.strip()[:80], objective=message.strip()[:2000],
                               language=language, state={"conversation": [], "web_domains": []})
        case_id = case["case_id"]
    summary = api.case_summary(case_id)
    case = summary["case"]
    state = case.get("state") or {}
    conv = state.get("conversation", [])
    approvals = api.call("GET", f"/cases/{case_id}/approvals").get("results", [])
    ref = {"stage": case["current_stage"], "approved": dict(summary.get("approved_versions") or {}), "approvals": approvals}
    cpc = CPCResolver(api)
    profile = config.AGENT_PROFILES["Main_Agent"]
    sub_runs = []
    counter = {"n": 0}

    ex = api.start_execution(case_id, agent_role="Main_Agent", operation_mode="USER_TURN", model_profile=profile,
                             model_id=config.MODEL_PROFILES[profile]["model_id"], prompt_version=config.PROMPT_VERSION,
                             task={"user_id": user_id, "message": message[:2000]})
    main_exec = ex["execution_id"]

    # ── control-tool callbacks ─────────────────────────────────────────────
    def cb_run_sub_agent(args):
        role, mode = args["agent_role"], args["operation_mode"]
        if role not in T.ROLE_TOOLS or role == "Main_Agent":
            return {"error": f"unknown agent_role {role}"}, True
        counter["n"] += 1
        inputs = args.get("inputs") or {}
        task = {
            "task_id": f"{case_id}-{ref['stage']}-{counter['n']:03d}", "case_id": case_id, "agent_role": role,
            "operation_mode": mode, "purpose": args.get("purpose"), "current_stage": ref["stage"],
            "approved_versions": {**ref["approved"], **(args.get("approved_versions") or {})},
            "input_scope": {"search_scope_mode": state.get("search_scope_mode", "NOT_YET_SELECTED"),
                            "target_candidate_ids": inputs.get("target_candidate_ids")},
            "inputs": inputs, "task_prompt": args["task_prompt"],
            "completion_criteria": args.get("completion_criteria"), "required_output": args.get("required_output"),
            "permissions": {"patent_search": "execute", "external_web": "whitelist" if role in ("Sub_Agent_6", "Sub_Agent_7") else "deny"},
        }
        sub_usage = llm.Usage()
        t0 = time.time()
        emit({"event": "tool_running", "tool": "run_sub_agent", "label": f"{role} · {mode}", "agent_role": role, "operation_mode": mode})
        if (role, mode) in BATCH_MODES:
            bex = api.start_execution(case_id, task_id=task["task_id"], agent_role=role, operation_mode=mode,
                                      model_profile=config.AGENT_PROFILES["Screening_Batch" if role == "Sub_Agent_3" else "Reading_Batch"],
                                      prompt_version=config.PROMPT_VERSION, task=task)
            bexec = bex["execution_id"]
            try:
                scope_text = _version_text(api, case_id, "scope_version", ref["approved"].get("scope_version"))
                if role == "Sub_Agent_3":
                    cv = inputs.get("criteria_version") or ref["approved"].get("screening_criteria_version")
                    result = BO.screening_batches(
                        api, case_id, bexec, inputs.get("population_id"), inputs["screening_result_version"], cv,
                        _version_text(api, case_id, "screening_criteria_version", cv), scope_text,
                        stage="second" if mode == "SECOND_SCREENING" else ("rejudgment" if mode == "REJUDGMENT" else "first"),
                        time_left_ms=time_left_ms, usage=sub_usage,
                        include_claims=bool(inputs.get("include_claims", mode != "FIRST_SCREENING_EXECUTION")),
                        claims_chars=int(inputs.get("claims_chars") or 6000), batch_size=inputs.get("batch_size"),
                        max_batches=inputs.get("max_batches"), patent_ids=inputs.get("patent_ids"),
                        target_candidate_ids=inputs.get("target_candidate_ids"))
                else:
                    tv = inputs.get("taxonomy_version") or ref["approved"].get("taxonomy_version")
                    result = BO.reading_batches(
                        api, case_id, bexec, inputs["patent_ids"], inputs["reading_result_version"], tv,
                        _version_text(api, case_id, "taxonomy_version", tv), scope_text, inputs.get("reading_questions"),
                        time_left_ms=time_left_ms, usage=sub_usage, operation_mode=mode,
                        claims_chars=int(inputs.get("claims_chars") or 14000), batch_size=inputs.get("batch_size"),
                        max_batches=inputs.get("max_batches"))
                status = AR.exec_status(result.get("status"))
            except KeyError as e:
                result = {"status": "Execution conditions missing", "summary": f"missing required input {e} for {role} {mode}"}
                status = "conditions_missing"
            except Exception as e:
                result = {"status": "Failed", "summary": f"{type(e).__name__}: {str(e)[:500]}"}
                status = "failed"
            api.finish_execution(case_id, bexec, status=status, input_tokens=sub_usage.input_tokens, output_tokens=sub_usage.output_tokens,
                                 estimated_cost=sub_usage.estimated_cost(), latency_ms=int((time.time() - t0) * 1000),
                                 retry_count=sub_usage.retries, stop_reason="batch", result_summary={"summary": result.get("summary"), "counts": result.get("counts")},
                                 resume_point=result.get("resume_point"))
            run = {"result": result, "execution_id": bexec, "usage": sub_usage.summary(), "turns": 0, "tool_calls": result.get("batches", 0)}
        else:
            run = AR.run_sub_agent(role, api, case_id, cpc, task, time_left_ms, profile=args.get("model_profile"),
                                   extra_domains=state.get("web_domains"), budget=args.get("budget"), parent_execution_id=main_exec)
            u = run["usage"]
            sub_usage.input_tokens, sub_usage.output_tokens = u["input_tokens"], u["output_tokens"]
            sub_usage.cache_read_tokens, sub_usage.cache_write_tokens = u["cache_read_tokens"], u["cache_write_tokens"]
            sub_usage.calls, sub_usage.latency_ms, sub_usage.retries = u["calls"], u["latency_ms"], u["retries"]
            sub_usage.by_model = u["by_model"]
        total_usage.merge(sub_usage)
        result = run["result"]
        art = api.create_artifact(case_id, artifact_type="sub_agent_result", label=f"{role} {mode}", stage=ref["stage"],
                                  version_refs=task["approved_versions"],
                                  content={"task": task, "result": result, "usage": run["usage"], "execution_id": run["execution_id"]},
                                  created_by_execution=run["execution_id"])
        compact = {k: result.get(k) for k in ("status", "summary", "completed_scope", "counts", "artifacts", "open_questions",
                                                "risks", "recommended_next_actions", "version_updates", "resume_point")}
        compact["findings"] = (result.get("findings") or [])[:15]
        compact["role_output"] = _trim(result.get("role_output") or {}, 9000)
        compact.update({"artifact_id": art["artifact_id"], "execution_id": run["execution_id"],
                        "tokens": {"input": run["usage"]["input_tokens"], "output": run["usage"]["output_tokens"]},
                        "elapsed_s": round(time.time() - t0, 1), "tool_calls": run.get("tool_calls")})
        sub_runs.append({"agent_role": role, "operation_mode": mode, "status": result.get("status"),
                         "artifact_id": art["artifact_id"], "execution_id": run["execution_id"], "elapsed_s": compact["elapsed_s"]})
        emit({"event": "tool_done", "tool": "run_sub_agent", "label": f"{role} · {mode} · {result.get('status')}",
              "error": None if str(result.get("status", "")).lower().startswith(("completed", "partially")) else result.get("status")})
        return compact, False

    def cb_record_approval(args):
        r = api.create_approval(case_id, stage=args["stage"], decision=args["decision"], approval_object=args.get("approval_object") or {},
                                user_text=args.get("user_text"), affected_versions=args.get("affected_versions"), user_id=user_id)
        ref["approvals"].append(r)
        return {"approval_id": r["approval_id"], "stage": r["stage"], "decision": r["decision"]}, False

    def cb_approve_version(args):
        r = api.approve_version(case_id, args["version_type"], args["version_id"], approved_by=user_id)
        ref["approved"][args["version_type"]] = args["version_id"]
        return {"version_type": r["version_type"], "version_id": r["version_id"], "status": r["status"]}, False

    def cb_set_stage(args):
        target = args["stage"]
        ok, reasons = SR.can_enter(target, ref["stage"], ref["approved"], ref["approvals"])
        if not ok:
            return {"ok": False, "stage": ref["stage"], "blocked_by": reasons}, True
        api.patch_case(case_id, current_stage=target, state_merge={"stage_history": (state.get("stage_history") or []) + [
            {"from": ref["stage"], "to": target, "at": dt.datetime.utcnow().isoformat(), "reason": args.get("reason")}]})
        ref["stage"] = target
        return {"ok": True, "stage": target, "brief": SR.stage_brief(target, ref["approved"], ref["approvals"])}, False

    def cb_update_case(args):
        fields = {k: args[k] for k in ("title", "objective", "language") if args.get(k)}
        if args.get("state_merge"):
            fields["state_merge"] = args["state_merge"]
            state.update(args["state_merge"])
        if not fields:
            return {"ok": True, "note": "nothing to update"}, False
        api.patch_case(case_id, **fields)
        return {"ok": True, "updated": list(fields.keys())}, False

    def cb_register_web_domains(args):
        doms = list(dict.fromkeys((state.get("web_domains") or []) + [d.strip().lower() for d in args["domains"] if d.strip()]))
        api.patch_case(case_id, state_merge={"web_domains": doms})
        state["web_domains"] = doms
        return {"web_domains": doms, "plus_global_allowlist": config.WEB_ALLOWLIST}, False

    ctx = {"api": api, "case_id": case_id, "execution_id": main_exec, "agent_role": "Main_Agent", "usage": usage, "cpc": cpc,
           "extra_domains": state.get("web_domains"),
           "main_callbacks": {"run_sub_agent": cb_run_sub_agent, "record_approval": cb_record_approval,
                              "approve_version": cb_approve_version, "set_stage": cb_set_stage,
                              "update_case": cb_update_case, "register_web_domains": cb_register_web_domains}}

    system = [AR.common_block() + "\n\n" + AR.load_prompt("11_main_runtime_rules.md"), AR.role_block("Main_Agent")]
    brief = SR.stage_brief(ref["stage"], ref["approved"], ref["approvals"])
    first = ("## Case snapshot\n```json\n" + json.dumps(_snapshot(summary, state), ensure_ascii=False, default=str) + "\n```\n"
             f"## Stage brief\n{brief}\n\n## Recent conversation\n{_history_text(conv[-config.LIMITS['conversation_turns_kept']:])}\n\n"
             f"## New user message ({user_id}, {dt.datetime.utcnow().isoformat()}Z)\n{message}")
    messages = [{"role": "user", "content": [{"text": first}]}]
    tool_specs = T.specs_for("Main_Agent")

    reply, forced_final, turns, stop_reason = None, False, 0, None
    while turns < 25 and reply is None:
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
            reply = llm.text_of(content)
            if resp["stop_reason"] == "max_tokens":
                reply += "\n\n[reply truncated at the model output limit]"
            break
        blocks = []
        for u in uses:
            if forced_final:
                blocks.append(llm.tool_result_block(u["toolUseId"], {"error": "time exhausted; reply to the user now"}, is_error=True)[0])
                continue
            t0 = time.time()
            if u["name"] != "run_sub_agent":
                emit({"event": "tool_running", "tool": u["name"], "label": u["name"].replace("_", " ")})
            out, is_err = T.execute(u["name"], u.get("input") or {}, ctx)
            if u["name"] != "run_sub_agent":
                emit({"event": "tool_done", "tool": u["name"], "error": (out.get("error") if is_err and isinstance(out, dict) else None)})
            log.info("[Main] tool %s %s in %.1fs", u["name"], "ERROR" if is_err else "ok", time.time() - t0)
            blocks.append(llm.tool_result_block(u["toolUseId"], out, is_error=is_err)[0])
        messages.append({"role": "user", "content": blocks})
        if time_left_ms() < config.LIMITS["min_remaining_ms"] and not forced_final:
            messages.append({"role": "user", "content": [{"text": "TIME BUDGET NEARLY EXHAUSTED: do not call tools; reply to the user now with what was done, what remains, and how to continue."}]})
            forced_final = True

    if reply is None:
        last = llm.text_of(messages[-1]["content"]) if messages[-1]["role"] == "assistant" else ""
        reply = (last or "") + f"\n\n[The assistant could not complete this turn: {stop_reason or 'turn budget exhausted'}. Work recorded so far is saved; say 'continue' to resume.]"

    total_usage.merge(usage)
    now = dt.datetime.utcnow().isoformat() + "Z"
    conv = conv + [{"role": "user", "text": message, "ts": now},
                   {"role": "assistant", "text": reply, "ts": now, "sub_agent_runs": sub_runs or None}]
    conv = conv[-config.LIMITS["conversation_turns_kept"]:]
    api.patch_case(case_id, state_merge={"conversation": conv, "last_turn_at": now})
    try:
        api.finish_execution(case_id, main_exec, status="completed" if not stop_reason else "failed", input_tokens=usage.input_tokens,
                             output_tokens=usage.output_tokens, estimated_cost=usage.estimated_cost(),
                             latency_ms=int((time.time() - t_start) * 1000), retry_count=usage.retries, stop_reason=stop_reason or "end_turn",
                             result_summary={"reply": reply[:2000], "sub_agent_runs": sub_runs, "turn_usage_total": total_usage.summary()})
    except Exception as e:
        log.warning("finish_execution(main) failed: %s", e)
    return {"case_id": case_id, "reply": reply, "stage": ref["stage"], "sub_agent_runs": sub_runs,
            "usage_main": usage.summary(), "usage_turn_total": total_usage.summary(),
            "execution_id": main_exec, "elapsed_s": round(time.time() - t_start, 1)}
