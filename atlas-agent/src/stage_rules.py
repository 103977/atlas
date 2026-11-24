"""
Deterministic workflow guard for the R1-R13 stages (01_Main_Agent section 3).
The Main Agent model decides WHAT to do; this module decides whether a transition is allowed.
"""

STAGES = ["R1", "R2", "R3", "R4A", "R4B", "R5", "R6", "R7", "R8", "R9", "R10", "R11", "R12", "R13", "DONE"]

DESCRIPTION = {
    "R1": "Receive user input",
    "R2": "Sub_Agent_1: understand and structure input; draft custom taxonomy",
    "R3": "USER GATE: approve or revise scope (scope_version)",
    "R4A": "Sub_Agent_6/7 optional discovery research",
    "R4B": "Sub_Agent_2: preliminary search and search strategy",
    "R5": "USER GATE: approve search strategy, full-search mode, taxonomy draft, screening policy",
    "R6": "Sub_Agent_3: full search, population formation, first-stage screening",
    "R7": "USER GATE: approve or revise first-stage results and applied criteria",
    "R8": "Sub_Agent_3: apply revisions and perform second-stage screening",
    "R9": "USER GATE: approve second-stage results and reading targets",
    "R10": "Sub_Agent_4: read patents, extract evidence, classify, integrate taxonomy",
    "R11": "USER GATE: select analyses and supplemental research",
    "R12": "Sub_Agent_6/7 optional analysis-stage research",
    "R13": "Sub_Agent_5: integrated analysis",
    "DONE": "Case closed",
}

USER_GATES = {"R3", "R5", "R7", "R9", "R11"}

# Which version types a gate approval is expected to approve
GATE_APPROVES = {
    "R3": ["scope_version"],
    "R5": ["search_strategy_version", "query_version", "screening_criteria_version", "taxonomy_version"],
    "R7": ["screening_criteria_version", "screening_result_version"],
    "R9": ["screening_result_version", "reading_policy_version"],
    "R11": ["analysis_selection_version"],
}

# Approved version types required BEFORE entering a stage
ENTRY_REQUIREMENTS = {
    "R4A": ["scope_version"],
    "R4B": ["scope_version"],
    "R6": ["scope_version", "search_strategy_version", "query_version", "screening_criteria_version"],
    "R8": ["screening_criteria_version"],
    "R10": ["screening_result_version", "taxonomy_version"],
    "R12": ["analysis_selection_version"],
    "R13": ["analysis_selection_version"],
}

# Gate approvals (recorded via record_approval with decision approve) required before entering
ENTRY_APPROVALS = {"R4A": "R3", "R4B": "R3", "R6": "R5", "R8": "R7", "R10": "R9", "R12": "R11", "R13": "R11"}

AGENT_FOR_STAGE = {
    "R2": ["Sub_Agent_1"], "R4A": ["Sub_Agent_6", "Sub_Agent_7"], "R4B": ["Sub_Agent_2"],
    "R6": ["Sub_Agent_3"], "R8": ["Sub_Agent_3"], "R10": ["Sub_Agent_4"],
    "R12": ["Sub_Agent_6", "Sub_Agent_7"], "R13": ["Sub_Agent_5"],
}

FORWARD = {
    "R1": ["R2"], "R2": ["R3"], "R3": ["R4A", "R4B"], "R4A": ["R4B"], "R4B": ["R5"], "R5": ["R6"],
    "R6": ["R7"], "R7": ["R8"], "R8": ["R9"], "R9": ["R10"], "R10": ["R11"], "R11": ["R12", "R13"],
    "R12": ["R13"], "R13": ["DONE"], "DONE": [],
}


def can_enter(target, current, approved_versions: dict, approvals: list):
    """Return (ok, reasons). Backward moves are always allowed; forward moves need the gate + versions."""
    if target not in STAGES:
        return False, [f"unknown stage {target}"]
    if STAGES.index(target) <= STAGES.index(current):
        return True, []           # rollback / re-execution
    if target not in FORWARD.get(current, []):
        return False, [f"cannot jump from {current} to {target}; allowed next: {FORWARD.get(current)}"]
    reasons = []
    for vt in ENTRY_REQUIREMENTS.get(target, []):
        if vt not in approved_versions:
            reasons.append(f"approved {vt} required")
    gate = ENTRY_APPROVALS.get(target)
    if gate:
        ok = any(a.get("stage") == gate and a.get("decision") == "approve" for a in approvals)
        if not ok:
            reasons.append(f"user approval at gate {gate} must be recorded (record_approval)")
    return (not reasons), reasons


def stage_brief(current, approved_versions, approvals):
    nxt = FORWARD.get(current, [])
    lines = [f"Current stage: {current} — {DESCRIPTION.get(current, '')}"]
    if current in USER_GATES:
        lines.append(f"This is a user gate. Expected approvals: {GATE_APPROVES.get(current)}")
    for n in nxt:
        ok, reasons = can_enter(n, current, approved_versions, approvals)
        lines.append(f"Next {n} ({DESCRIPTION[n]}): {'ALLOWED' if ok else 'BLOCKED: ' + '; '.join(reasons)}")
    return "\n".join(lines)
