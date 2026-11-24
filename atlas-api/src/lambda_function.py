"""
atlas-api — data and state API for the Atlas multi-agent patent landscape workflow.

Runs beside (not instead of) API-IPL. Same database, new atlas_* tables, new endpoints.

Entry points
  * HTTP API Gateway (payload v2) via Mangum             -> FastAPI routes below
  * Direct Lambda invoke {"atlas_admin": "<action>"}     -> admin.run (migrations, CPC loads)
  * Direct Lambda invoke {"atlas_http": {...}}           -> same FastAPI routes without the
    29s API Gateway limit, for long population builds. Shape:
      {"atlas_http": {"method": "POST", "path": "/populations", "query": {...}, "body": {...}}}
"""
import json
import logging
import os

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mangum import Mangum

log = logging.getLogger("atlas-api")

import admin
import db
from common import require_api_key
import routes_cases
import routes_cpc
import routes_patents
import routes_populations
import routes_search

app = FastAPI(
    title="Atlas API",
    description="Data, population, and case-state API for the Atlas patent landscape agents (Otsuka Holdings IPL)",
    version="0.1.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """Return the real error text as JSON so agents can read it and adapt (00_Common section 11)."""
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {str(exc)[:1500]}"})


guarded = [Depends(require_api_key)]
app.include_router(routes_search.router, dependencies=guarded)
app.include_router(routes_populations.router, dependencies=guarded)
app.include_router(routes_cpc.router, dependencies=guarded)
app.include_router(routes_patents.router, dependencies=guarded)
app.include_router(routes_cases.router, dependencies=guarded)


@app.get("/health")
def health():
    row = db.query_one("""
        SELECT (SELECT count(*) FROM patent_fulltext) AS patents,
               (SELECT count(*) FROM atlas_populations) AS populations,
               (SELECT count(*) FROM atlas_cases) AS cases,
               (SELECT count(*) FROM atlas_cpc_subclass WHERE patent_count IS NOT NULL) AS cpc_with_stats
    """)
    return {"status": "ok", "service": "atlas-api", "version": app.version, **row}


_mangum = Mangum(app, lifespan="off")


def _direct_to_v2_event(req: dict) -> dict:
    """Convert the compact direct-invoke shape into an HTTP API v2 proxy event."""
    method = (req.get("method") or "GET").upper()
    path = req.get("path") or "/"
    query = {k: str(v) for k, v in (req.get("query") or {}).items()}
    body = req.get("body")
    headers = {"content-type": "application/json", **{k.lower(): v for k, v in (req.get("headers") or {}).items()}}
    if os.environ.get("ATLAS_API_KEY") and "x-api-key" not in headers:
        headers["x-api-key"] = os.environ["ATLAS_API_KEY"]   # direct invoke is already IAM-authorised
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": "&".join(f"{k}={v}" for k, v in query.items()),
        "headers": headers,
        "queryStringParameters": query or None,
        "requestContext": {
            "http": {"method": method, "path": path, "protocol": "HTTP/1.1", "sourceIp": "127.0.0.1", "userAgent": "direct"},
            "stage": "$default", "requestId": "direct", "domainName": "direct", "accountId": "", "apiId": "direct",
            "time": "", "timeEpoch": 0,
        },
        "body": json.dumps(body) if body is not None and not isinstance(body, str) else body,
        "isBase64Encoded": False,
    }


def handler(event, context):
    if isinstance(event, dict):
        if "atlas_admin" in event:
            return admin.run(event["atlas_admin"])
        if "atlas_http" in event:
            resp = _mangum(_direct_to_v2_event(event["atlas_http"]), context)
            # unwrap for convenience: callers get {statusCode, body(parsed)}
            try:
                resp["body"] = json.loads(resp.get("body") or "null")
            except Exception:
                pass
            return resp
    return _mangum(event, context)
