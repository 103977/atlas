"""
atlas-ws-router-ipl — WebSocket route handler for the Atlas workflow, added to the existing
Protégé WebSocket API (protege-ws) as three NEW routes. Existing routes and Lambdas are untouched.

  atlaschat    {action:"atlaschat", query, caseId?}   -> enqueue to atlas-agent-queue (agent posts replies)
  atlascases   {action:"atlascases"}                  -> post {event:"atlas_cases", cases:[...]} for this user
  atlashistory {action:"atlashistory", caseId}        -> post {event:"atlas_history", caseId, messages:[...]}

Identity comes from the protege-connections table written by the existing $connect authorizer.
"""
import json
import os

import boto3

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
QUEUE_URL = os.environ["ATLAS_QUEUE_URL"]
CONNECTIONS_TABLE = os.environ.get("CONNECTIONS_TABLE", "protege-connections")
API_FN = os.environ.get("ATLAS_API_FUNCTION", "atlas-api-ipl")

sqs = boto3.client("sqs", region_name=REGION)
ddb = boto3.client("dynamodb", region_name=REGION)
lam = boto3.client("lambda", region_name=REGION)


def api(method, path, body=None, query=None):
    r = lam.invoke(FunctionName=API_FN, Payload=json.dumps({"atlas_http": {"method": method, "path": path, "body": body, "query": query or {}}}).encode())
    out = json.loads(r["Payload"].read())
    return out.get("statusCode", 500), out.get("body")


def post(domain, stage, connection_id, payload):
    """Best effort: a closed or invalid connection must not fail the route handler."""
    try:
        mgmt = boto3.client("apigatewaymanagementapi", region_name=REGION, endpoint_url=f"https://{domain}/{stage}")
        mgmt.post_to_connection(ConnectionId=connection_id, Data=json.dumps(payload, default=str).encode("utf-8"))
        return True
    except Exception as e:  # GoneException, BadRequestException (invalid id), throttling
        print(f"post_to_connection failed for {connection_id}: {type(e).__name__}: {str(e)[:200]}")
        return False


def user_of(connection_id):
    item = ddb.get_item(TableName=CONNECTIONS_TABLE, Key={"connectionId": {"S": connection_id}}).get("Item") or {}
    return item.get("userId", {}).get("S"), item.get("username", {}).get("S")


def handler(event, context):
    rc = event.get("requestContext", {})
    route, cid, domain, stage = rc.get("routeKey"), rc.get("connectionId"), rc.get("domainName"), rc.get("stage")
    try:
        body = json.loads(event.get("body") or "{}")
    except Exception:
        body = {}
    user_id, username = user_of(cid)
    if not user_id:
        post(domain, stage, cid, {"event": "error", "message": "Connection not recognised. Reconnect."})
        return {"statusCode": 401}

    if route == "atlaschat":
        sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=json.dumps({
            "connectionId": cid, "domainName": domain, "stage": stage,
            "userId": user_id, "username": username,
            "body": json.dumps({"query": body.get("query") or body.get("message") or "", "caseId": body.get("caseId")}),
        }))
        return {"statusCode": 200}

    if route == "atlascases":
        status, data = api("GET", "/cases", query={"user_id": user_id, "limit": 50})
        cases = [{"caseId": c["case_id"], "title": c.get("title"), "stage": c.get("current_stage"),
                  "status": c.get("status"), "updatedAt": c.get("updated_at")} for c in (data or {}).get("results", [])] if status < 400 else []
        post(domain, stage, cid, {"event": "atlas_cases", "cases": cases})
        return {"statusCode": 200}

    if route == "atlashistory":
        case_id = body.get("caseId")
        status, data = api("GET", f"/cases/{case_id}")
        if status >= 400 or not data or data.get("user_id") not in (user_id, None):
            post(domain, stage, cid, {"event": "error", "message": "case not found or not yours"})
            return {"statusCode": 404}
        conv = (data.get("state") or {}).get("conversation", [])
        messages = []
        for t in conv:
            for r in (t.get("sub_agent_runs") or []):
                messages.append({"role": "assistant", "type": "step", "tool": "run_sub_agent",
                                 "label": f"{r.get('agent_role')} · {r.get('operation_mode')} · {r.get('status')}", "done": True})
            messages.append({"role": t.get("role"), "type": "text", "text": t.get("text")})
        post(domain, stage, cid, {"event": "atlas_history", "caseId": case_id, "stage": data.get("current_stage"), "messages": messages})
        return {"statusCode": 200}

    post(domain, stage, cid, {"event": "error", "message": f"unknown route {route}"})
    return {"statusCode": 400}
