"""
Whitelist-only web access for Sub_Agent_6 / Sub_Agent_7 (00_Common 11.3) and PubMed E-utilities.
No general search engine. Blocked domains return an error that the agent must not route around.
"""
import datetime as dt
import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

import config

log = logging.getLogger("atlas.web")

UA = "Mozilla/5.0 (compatible; AtlasIPL/0.1; +internal research tool; contact rattan.nikhil.a@otsuka.jp)"


def domain_allowed(url, extra_domains=None):
    try:
        host = urllib.parse.urlparse(url).hostname or ""
    except Exception:
        return False, ""
    host = host.lower()
    allow = list(config.WEB_ALLOWLIST) + [d.lower() for d in (extra_domains or [])]
    for d in allow:
        if host == d or host.endswith("." + d):
            return True, d
    return False, host


_tag_re = re.compile(r"<[^>]+>")
_ws_re = re.compile(r"[ \t\r\f\v]+")


def html_to_text(raw: str):
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
    if m:
        title = html.unescape(_tag_re.sub("", m.group(1))).strip()
    s = re.sub(r"<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    s = re.sub(r"<br\s*/?>|</(p|div|li|tr|h\d|section|article|td|th|table|ul|ol)>", "\n", s, flags=re.I)
    s = _tag_re.sub(" ", s)
    s = html.unescape(s)
    s = _ws_re.sub(" ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return title, s.strip()


def web_fetch(url, extra_domains=None, max_chars=None, offset=0):
    max_chars = max_chars or config.LIMITS["web_fetch_max_chars"]
    ok, matched = domain_allowed(url, extra_domains)
    if not ok:
        return {"error": f"domain '{matched}' is not on the whitelist. Allowed source types: government, regulator, "
                         f"official company IR / press / product domains registered for this case. Do not retry.",
                "url": url, "blocked": True}
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.5"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = r.headers.get("Content-Type", "")
            raw = r.read(2_000_000)
            final_url = r.geturl()
            status = r.status
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code} fetching {url}", "url": url, "status": e.code}
    except Exception as e:
        return {"error": f"fetch failed: {type(e).__name__}: {str(e)[:200]}", "url": url}
    if "pdf" in ctype.lower() or raw[:5] == b"%PDF-":
        return {"url": url, "final_url": final_url, "status": status, "content_type": ctype,
                "error": "PDF content cannot be parsed in this runtime; record the URL as a source and mark NOT_RETRIEVED for its text"}
    text = raw.decode("utf-8", "replace")
    if "json" in ctype.lower():
        title, body = "", text
    else:
        title, body = html_to_text(text)
    total = len(body)
    chunk = body[offset:offset + max_chars]
    return {"url": url, "final_url": final_url, "status": status, "content_type": ctype, "domain_matched": matched,
            "title": title, "retrieved_at": dt.date.today().isoformat(), "text": chunk,
            "text_chars_total": total, "offset": offset, "truncated": offset + max_chars < total,
            "note": "store only normalized facts, minimal quotes and the locator (00_Common 11.3)"}


# ── PubMed (NCBI E-utilities) ────────────────────────────────────────────────
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


def _eutil(endpoint, params):
    p = {"db": "pubmed", "tool": "atlas-ipl", **params}
    if config.NCBI_API_KEY:
        p["api_key"] = config.NCBI_API_KEY
    if config.NCBI_EMAIL:
        p["email"] = config.NCBI_EMAIL
    url = f"{EUTILS}/{endpoint}?{urllib.parse.urlencode(p)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def pubmed_search(query, max_results=10, date_from=None):
    if not config.PUBMED_ENABLED:
        return {"error": "PubMed access is disabled in this runtime"}
    n = max(1, min(int(max_results or 10), 20))
    try:
        params = {"term": query, "retmax": n, "retmode": "json", "sort": "relevance"}
        if date_from:
            params.update({"mindate": date_from, "maxdate": "3000", "datetype": "pdat"})
        sj = json.loads(_eutil("esearch.fcgi", params))
        ids = sj.get("esearchresult", {}).get("idlist", [])
        total = int(sj.get("esearchresult", {}).get("count", 0))
        if not ids:
            return {"query": query, "total_hits": total, "results": [], "note": "no matches; try MeSH terms or synonyms"}
        summ = json.loads(_eutil("esummary.fcgi", {"id": ",".join(ids), "retmode": "json"})).get("result", {})
        abstracts = _eutil("efetch.fcgi", {"id": ",".join(ids), "rettype": "abstract", "retmode": "text"})
        recs = [a.strip() for a in re.split(r"\n{3,}", abstracts) if a.strip()]
        results = []
        for i, pmid in enumerate(ids):
            s = summ.get(pmid, {})
            authors = [a.get("name") for a in s.get("authors", [])][:5]
            results.append({"pmid": pmid, "title": s.get("title"), "journal": s.get("fulljournalname") or s.get("source"),
                            "pub_date": s.get("pubdate"), "authors": authors, "pub_types": s.get("pubtype", []),
                            "doi": next((x.get("value") for x in s.get("articleids", []) if x.get("idtype") == "doi"), None),
                            "abstract": (recs[i] if i < len(recs) else "")[:2500],
                            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"})
        return {"query": query, "total_hits": total, "returned": len(results), "results": results,
                "retrieved_at": dt.date.today().isoformat(),
                "note": "abstract-level only; do not claim methods or results not stated in the abstract"}
    except Exception as e:
        return {"error": f"PubMed search failed: {type(e).__name__}: {str(e)[:200]}", "query": query}
