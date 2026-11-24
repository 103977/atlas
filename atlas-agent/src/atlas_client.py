"""
Client for atlas-api. Always uses direct Lambda invocation ({"atlas_http": ...}) so population
builds are not cut off by the 30 s HTTP API limit and no API key has to be shipped here.
"""
import json
import logging

import boto3
from botocore.config import Config

import config

log = logging.getLogger("atlas.api")


class AtlasAPIError(Exception):
    def __init__(self, status, detail, method=None, path=None):
        super().__init__(f"{method} {path} -> {status}: {detail}")
        self.status = status
        self.detail = detail


class AtlasAPI:
    def __init__(self, function_name=None):
        self.fn = function_name or config.ATLAS_API_FUNCTION
        self.lam = boto3.client("lambda", region_name=config.REGION,
                                config=Config(read_timeout=900, connect_timeout=10, retries={"max_attempts": 0}))

    def call(self, method, path, body=None, query=None):
        payload = {"atlas_http": {"method": method, "path": path, "body": body, "query": query or {}}}
        resp = self.lam.invoke(FunctionName=self.fn, InvocationType="RequestResponse",
                               Payload=json.dumps(payload, default=str).encode("utf-8"))
        raw = resp["Payload"].read()
        if resp.get("FunctionError"):
            raise AtlasAPIError(500, raw.decode("utf-8", "replace")[:800], method, path)
        out = json.loads(raw)
        status = out.get("statusCode", 500)
        data = out.get("body")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                pass
        if status >= 400:
            detail = data.get("detail") if isinstance(data, dict) else data
            raise AtlasAPIError(status, detail, method, path)
        return data

    # ── convenience wrappers ───────────────────────────────────────────────
    def health(self):
        return self.call("GET", "/health")

    # cases
    def get_case(self, case_id):
        return self.call("GET", f"/cases/{case_id}")

    def create_case(self, **kw):
        return self.call("POST", "/cases", kw)

    def patch_case(self, case_id, **kw):
        return self.call("PATCH", f"/cases/{case_id}", kw)

    def case_summary(self, case_id):
        return self.call("GET", f"/cases/{case_id}/summary")

    def create_version(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/versions", kw)

    def list_versions(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/versions", query=q)

    def get_version(self, case_id, vtype, vid):
        return self.call("GET", f"/cases/{case_id}/versions/{vtype}/{vid}")

    def approve_version(self, case_id, vtype, vid, approved_by=None):
        return self.call("POST", f"/cases/{case_id}/versions/{vtype}/{vid}/approve", {"approved_by": approved_by})

    def create_approval(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/approvals", kw)

    def start_execution(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/executions", kw)

    def finish_execution(self, case_id, execution_id, **kw):
        return self.call("PATCH", f"/cases/{case_id}/executions/{execution_id}", kw)

    def create_artifact(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/artifacts", kw)

    def list_artifacts(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/artifacts", query=q)

    def get_artifact(self, case_id, artifact_id):
        return self.call("GET", f"/cases/{case_id}/artifacts/{artifact_id}")

    def upsert_screening(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/screening", kw)

    def screening_counts(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/screening/counts", query=q)

    def list_screening(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/screening", query=q)

    def upsert_classifications(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/classifications", kw)

    def list_classifications(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/classifications", query=q)

    def upsert_readings(self, case_id, **kw):
        return self.call("POST", f"/cases/{case_id}/readings", kw)

    def list_readings(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/readings", query=q)

    def insert_metrics(self, case_id, rows):
        return self.call("POST", f"/cases/{case_id}/metrics", {"rows": rows})

    def list_metrics(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/metrics", query=q)

    def insert_facts(self, case_id, facts):
        return self.call("POST", f"/cases/{case_id}/external_facts", {"facts": facts})

    def list_facts(self, case_id, **q):
        return self.call("GET", f"/cases/{case_id}/external_facts", query=q)

    # search / populations
    def search_count(self, spec):
        return self.call("POST", "/search/count", spec)

    def search_preview(self, spec):
        return self.call("POST", "/search/preview", spec)

    def create_population(self, spec):
        return self.call("POST", "/populations", spec)

    def population_setop(self, **kw):
        return self.call("POST", "/populations/setop", kw)

    def population_from_ids(self, **kw):
        return self.call("POST", "/populations/from_ids", kw)

    def population_overlap(self, population_ids):
        return self.call("POST", "/populations/overlap", {"population_ids": population_ids})

    def get_population(self, pid):
        return self.call("GET", f"/populations/{pid}")

    def population_members(self, pid, **q):
        return self.call("GET", f"/populations/{pid}/members", query=q)

    def population_sample(self, pid, **q):
        return self.call("GET", f"/populations/{pid}/sample", query=q)

    def population_owners(self, pid, **q):
        return self.call("GET", f"/populations/{pid}/owners", query=q)

    def population_families(self, pid, **q):
        return self.call("GET", f"/populations/{pid}/families", query=q)

    def population_cpc(self, pid, **q):
        return self.call("GET", f"/populations/{pid}/cpc", query=q)

    def population_years(self, pid):
        return self.call("GET", f"/populations/{pid}/years")

    # cpc
    def cpc_subclasses(self, **q):
        return self.call("GET", "/cpc/subclasses", query=q)

    def cpc_subclass(self, code):
        return self.call("GET", f"/cpc/subclasses/{code}")

    def cpc_groups(self, **q):
        return self.call("GET", "/cpc/groups", query=q)

    def cpc_group_search(self, **q):
        return self.call("GET", "/cpc/groups/search", query=q)

    def cpc_group(self, code):
        return self.call("GET", f"/cpc/groups/{code}")

    # patents
    def patents_text(self, patent_ids, include_claims=False, claims_chars=0):
        return self.call("POST", "/patents/text", {"patent_ids": patent_ids, "include_claims": include_claims,
                                                   "claims_chars": claims_chars})

    def patent(self, patent_id):
        return self.call("GET", f"/patents/{patent_id}")
