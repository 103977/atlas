"""
atlas-agent — Lambda entry point for the Atlas multi-agent workflow (Main Agent + 7 Sub Agents).

Direct invoke payloads:
  {"atlas_chat": {"user_id": "...", "message": "...", "case_id": "optional", "language": "optional"}}
      -> one Main Agent turn. Returns {case_id, reply, stage, sub_agent_runs, usage_*}.
  {"atlas_admin": "ping"}   -> health of this function, atlas-api, and the model profile map.

SQS trigger (queue atlas-agent-queue, fed by the WebSocket route "atlaschat"):
  record body = {"connectionId", "domainName", "stage", "userId", "username", "body": "{query, caseId}"}
      -> runs the turn and streams events to the WebSocket connection:
         conversation(conversationId=case_id) · tool_running / tool_done · text (final reply) · done | error
"""
import json
import logging
import traceback

import boto3

import config
import main_agent
from atlas_client import AtlasAPI

# Lambda pre-installs a root handler, so basicConfig is a no-op there; set the level explicitly.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logging.getLogger().setLevel(logging.INFO)
for _n in ("botocore", "boto3", "urllib3"):
    logging.getLogger(_n).setLevel(logging.WARNING)
log = logging.getLogger("atlas.lambda")

_api = None


def api():
    global _api
    if _api is None:
        _api = AtlasAPI()
    return _api


class WsSender:
    """Posts events to one API Gateway WebSocket connection; swallows GoneException (client left)."""

    def __init__(self, domain, stage, connection_id):
        self.client = boto3.client("apigatewaymanagementapi", region_name=config.REGION, endpoint_url=f"https://{domain}/{stage}")
        self.cid = connection_id
        self.alive = True

    def __call__(self, payload):
        if not self.alive:
            return
        try:
            self.client.post_to_connection(ConnectionId=self.cid, Data=json.dumps(payload, default=str).encode("utf-8"))
        except Exception as e:
            if "GoneException" in type(e).__name__ or "410" in str(e):
                self.alive = False
                log.info("ws connection %s gone", self.cid)
            else:
                log.warning("ws post failed: %s", e)


def _handle_ws_record(record, time_left):
    msg = json.loads(record["body"])
    send = WsSender(msg["domainName"], msg["stage"], msg["connectionId"])
    try:
        body = json.loads(msg.get("body") or "{}")
    except Exception:
        body = {}
    query = (body.get("query") or "").strip()
    case_id = body.get("caseId") or None
    user_id = msg.get("userId") or "anonymous"
    if not query:
        send({"event": "error", "message": "query is required"}); return
    try:
        if not case_id:
            c = api().create_case(user_id=user_id, title=query[:80], objective=query[:2000], state={"conversation": [], "web_domains": []})
            case_id = c["case_id"]
        send({"event": "conversation", "conversationId": case_id, "caseId": case_id, "userId": user_id})
        send({"event": "tool_running", "tool": "main_agent", "label": "Main Agent reviewing the case"})
        out = main_agent.chat_turn(api(), user_id, query, case_id, time_left, progress=send)
        send({"event": "tool_done", "tool": "main_agent", "error": None})
        send({"event": "text", "text": out["reply"]})
        send({"event": "done", "status": "complete", "conversationId": case_id, "caseId": case_id, "stage": out.get("stage"),
              "sub_agent_runs": out.get("sub_agent_runs"), "elapsed_s": out.get("elapsed_s")})
    except Exception as e:
        log.exception("ws turn failed")
        send({"event": "error", "message": f"{type(e).__name__}: {str(e)[:400]}"})
        send({"event": "done", "status": "error", "conversationId": case_id})


def handler(event, context):
    time_left = (lambda: context.get_remaining_time_in_millis()) if context else (lambda: 10 ** 9)
    try:
        if isinstance(event, dict) and "Records" in event:
            for rec in event["Records"]:
                _handle_ws_record(rec, time_left)
            return {"statusCode": 200}
        if isinstance(event, dict) and "atlas_chat" in event:
            p = event["atlas_chat"] or {}
            msg = (p.get("message") or "").strip()
            if not msg:
                return {"error": "message is required"}
            return main_agent.chat_turn(api(), p.get("user_id") or "anonymous", msg, p.get("case_id"), time_left, p.get("language"))
        if isinstance(event, dict) and "atlas_admin" in event:
            return {"ok": True, "function": config.SELF_FUNCTION, "api_health": api().health(),
                    "model_profiles": {k: v["model_id"] for k, v in config.MODEL_PROFILES.items()},
                    "agent_profiles": config.AGENT_PROFILES, "prompt_version": config.PROMPT_VERSION,
                    "web_allowlist": config.WEB_ALLOWLIST}
        return {"error": "unsupported event; use {'atlas_chat': {...}}, {'atlas_admin': 'ping'} or an SQS trigger"}
    except Exception as e:
        log.exception("handler failed")
        return {"error": f"{type(e).__name__}: {str(e)[:800]}", "trace": traceback.format_exc()[-3000:]}
