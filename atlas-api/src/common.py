"""Shared helpers: API-key guard, id generation, small utilities."""
import os
import uuid
from typing import Optional

from fastapi import Header, HTTPException

API_KEY = os.environ.get("ATLAS_API_KEY", "")


def require_api_key(x_api_key: Optional[str] = Header(default=None)):
    """If ATLAS_API_KEY is set in the environment, every non-health route needs it."""
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="invalid or missing x-api-key")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def clean_list(values, upper=False, lower=False):
    out = []
    for v in values or []:
        if v is None:
            continue
        s = str(v).strip()
        if not s:
            continue
        if upper:
            s = s.upper()
        if lower:
            s = s.lower()
        if s not in out:
            out.append(s)
    return out


def split_csv(value: Optional[str]):
    if not value:
        return []
    return [p.strip() for p in value.split(",") if p.strip()]
