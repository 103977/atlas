"""
Terminal client for the Atlas Main Agent.

  python chat.py "Build a landscape of GnRH antagonists for endometriosis"   # new case (or continues the last one)
  python chat.py --new "..."                                                 # force a new case
  python chat.py --case CASE-ID "..."                                        # specific case
  python chat.py --summary                                                   # print the case summary from atlas-api

The agent is invoked asynchronously and the reply is read back from the case state, so turns
that run for many minutes do not depend on one long-held HTTPS connection (corporate proxies
drop those). The last case id is remembered in .atlas_case next to this file.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time

import boto3
from botocore.config import Config

# Windows consoles default to a legacy code page (cp932 here); always emit UTF-8.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, ".atlas_case")
REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
FN = os.environ.get("ATLAS_AGENT_FUNCTION", "atlas-agent-ipl")
API_FN = os.environ.get("ATLAS_API_FUNCTION", "atlas-api-ipl")
POLL_S = 10
MAX_WAIT_S = 960

lam = boto3.client("lambda", region_name=REGION, config=Config(read_timeout=120, connect_timeout=10, retries={"max_attempts": 0}))


def api(method, path, body=None, query=None):
    r = lam.invoke(FunctionName=API_FN, InvocationType="RequestResponse",
                   Payload=json.dumps({"atlas_http": {"method": method, "path": path, "body": body, "query": query or {}}}).encode())
    out = json.loads(r["Payload"].read())
    if r.get("FunctionError") or out.get("statusCode", 500) >= 400:
        print("API ERROR:", json.dumps(out, indent=1)[:2000]); sys.exit(1)
    return out["body"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("message", nargs="?")
    ap.add_argument("--case")
    ap.add_argument("--new", action="store_true")
    ap.add_argument("--user", default=os.environ.get("USERNAME") or os.environ.get("USER") or "user")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--last", action="store_true", help="print the last assistant reply of the case and exit")
    a = ap.parse_args()

    case_id = a.case
    if not case_id and not a.new and os.path.exists(STATE):
        case_id = open(STATE).read().strip() or None

    if a.summary or a.last:
        if not case_id:
            print("no case id"); sys.exit(1)
        if a.summary:
            body = api("GET", f"/cases/{case_id}/summary")
            body.get("case", {}).pop("state", None)
            print(json.dumps(body, indent=1, ensure_ascii=False, default=str)[:12000])
        else:
            c = api("GET", f"/cases/{case_id}")
            conv = c["state"].get("conversation", [])
            print(conv[-1]["text"] if conv else "(no conversation yet)")
            print(f"\ncase {case_id} | stage {c['current_stage']}")
        return

    if not a.message:
        ap.error("message required")

    if not case_id:
        c = api("POST", "/cases", {"user_id": a.user, "title": a.message.strip()[:80], "objective": a.message.strip()[:2000],
                                   "state": {"conversation": [], "web_domains": []}})
        case_id = c["case_id"]
    with open(STATE, "w") as f:
        f.write(case_id)
    before = len(api("GET", f"/cases/{case_id}")["state"].get("conversation", []))

    t0 = time.time()
    print(f"[case: {case_id}] sending (async) ... long stages can take up to 15 minutes")
    lam.invoke(FunctionName=FN, InvocationType="Event",
               Payload=json.dumps({"atlas_chat": {"user_id": a.user, "message": a.message, "case_id": case_id}}).encode())

    while time.time() - t0 < MAX_WAIT_S:
        time.sleep(POLL_S)
        c = api("GET", f"/cases/{case_id}")
        conv = c["state"].get("conversation", [])
        if len(conv) > before and conv[-1]["role"] == "assistant":
            last = conv[-1]
            print("=" * 100); print(last["text"]); print("=" * 100)
            runs = ", ".join(f"{r['agent_role']}:{r['operation_mode']}={r['status']} ({r['elapsed_s']}s)" for r in (last.get("sub_agent_runs") or []))
            print(f"case {case_id} | stage {c['current_stage']} | {round(time.time() - t0)}s" + (f" | sub agents: {runs}" if runs else ""))
            return
        el = round(time.time() - t0)
        print(f"  ... {el}s, stage {c['current_stage']}, waiting", end="\r")
    print(f"\nno reply after {MAX_WAIT_S}s. The turn may have hit the Lambda limit; run with --last later or check CloudWatch.")


if __name__ == "__main__":
    main()
