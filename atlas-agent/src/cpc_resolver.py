"""
CPC resolver: semantic mapping by a classification specialist model, then deterministic
verification against the reference tables, then group-level retrieval + selection.

  resolve(query) ->
    1. model proposes 1-5 subclasses from the full official subclass list (cached in the prompt)
       plus a breadth opinion and candidate search terms
    2. every code is verified via atlas-api (/cpc/subclasses/{code}); unknown codes are rejected
    3. optionally, candidate groups are retrieved by title similarity inside the verified
       subclasses and the model selects the relevant ones; selections are verified again
"""
import json
import logging

import config
import llm

log = logging.getLogger("atlas.cpc")

MAPPING_SYSTEM = """You are a CPC (Cooperative Patent Classification) specialist. You receive a plain-language
technology concept and the COMPLETE official list of CPC subclasses (code: title, corpus patent count,
measured breadth). Your job is to propose the subclasses that best capture the concept and to judge
whether each is far broader than the concept itself.

Rules:
- Propose 1 to 5 codes, best first. Use ONLY codes from the list. Never invent a code.
- For each code give a one-sentence reason and a confidence HIGH | MEDIUM | LOW.
- breadth_opinion: "narrow" if the best code tightly matches the concept (e.g. lithium batteries -> H01M),
  "broad" if the best codes cover far more than the concept (e.g. a disease -> A61K/A61P = all of medicine).
- candidate_terms: 6-12 specific search terms (synonyms, drug/target/mechanism names, materials, variants)
  that a text search would need to isolate the concept inside those subclasses. Empty if breadth is narrow
  and the code alone suffices.
- Finish by calling the tool propose_cpc_codes exactly once. No prose outside the tool call."""

PROPOSE_TOOL = {
    "name": "propose_cpc_codes",
    "description": "Return the proposed CPC subclasses for the concept.",
    "input_schema": {
        "type": "object",
        "properties": {
            "codes": {"type": "array", "items": {"type": "object", "properties": {
                "code": {"type": "string"}, "reason": {"type": "string"},
                "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]}},
                "required": ["code", "reason", "confidence"]}},
            "breadth_opinion": {"type": "string", "enum": ["narrow", "broad", "uncertain"]},
            "candidate_terms": {"type": "array", "items": {"type": "string"}},
            "rationale": {"type": "string"},
        },
        "required": ["codes", "breadth_opinion", "candidate_terms"],
    },
}

GROUP_SELECT_SYSTEM = """You are a CPC specialist choosing main groups / subgroups for a concept. You receive the concept,
the verified subclasses, and candidate groups retrieved from the official CPC scheme (code, hierarchy
level, title path, corpus family count). Select the groups that genuinely capture the concept. Prefer
the most specific group that still covers the concept; include a broader parent only if the concept
spans several of its children. Do not select groups that merely share a word. Finish by calling
select_cpc_groups exactly once."""

SELECT_TOOL = {
    "name": "select_cpc_groups",
    "description": "Return the selected CPC groups.",
    "input_schema": {
        "type": "object",
        "properties": {
            "groups": {"type": "array", "items": {"type": "object", "properties": {
                "code": {"type": "string"}, "reason": {"type": "string"},
                "role": {"type": "string", "enum": ["CENTRAL", "ADJACENT", "GATE"]}},
                "required": ["code", "reason", "role"]}},
            "notes": {"type": "string"},
        },
        "required": ["groups"],
    },
}


class CPCResolver:
    def __init__(self, api):
        self.api = api
        self._subclass_text = None

    def subclass_list_text(self):
        if self._subclass_text is None:
            data = self.api.cpc_subclasses(limit=700)
            rows = sorted(data["results"], key=lambda r: r["cpc_subclass"])
            lines = [f"{r['cpc_subclass']}: {r['title']}  [patents={r['patent_count'] or 0}, breadth={r['breadth']}]"
                     for r in rows]
            self._subclass_text = "## COMPLETE CPC SUBCLASS LIST (scheme 2026.08, corpus counts)\n" + "\n".join(lines)
        return self._subclass_text

    def _verify_subclass(self, code):
        code = (code or "").strip().upper().replace(" ", "")
        try:
            d = self.api.cpc_subclass(code)
            return {"code": code, "verified": True, "title": d["title"], "patent_count": d["patent_count"],
                    "family_count": d["family_count"], "corpus_share": d["corpus_share"],
                    "breadth_measured": d["breadth"], "main_group_count": d.get("main_group_count")}
        except Exception as e:
            return {"code": code, "verified": False, "error": str(getattr(e, "detail", e))[:200]}

    def resolve(self, query, max_codes=5, resolve_groups=False, usage=None, profile=None):
        profile = profile or config.AGENT_PROFILES["CPC_Resolver"]
        resp = llm.converse(profile, [MAPPING_SYSTEM, self.subclass_list_text()],
                            [{"role": "user", "content": [{"text": f'Technology concept: "{query}". '
                                                                     f"Propose the best CPC subclasses (max {max_codes}) and call propose_cpc_codes."}]}],
                            tools=[PROPOSE_TOOL], usage=usage, max_tokens=4000)
        uses = llm.tool_uses(resp["content"])
        if not uses:
            return {"query": query, "subclasses": [], "rejected_codes": [], "error": "model returned no proposal",
                    "model_text": llm.text_of(resp["content"])[:500]}
        proposal = uses[0]["input"]
        verified, rejected = [], []
        for c in (proposal.get("codes") or [])[:max_codes]:
            v = self._verify_subclass(c.get("code"))
            v.update({"reason": c.get("reason"), "confidence": c.get("confidence")})
            (verified if v["verified"] else rejected).append(v)
        out = {
            "query": query,
            "subclasses": verified,
            "rejected_codes": rejected,
            "breadth_opinion_model": proposal.get("breadth_opinion"),
            "candidate_terms": proposal.get("candidate_terms") or [],
            "rationale": proposal.get("rationale"),
            "verified_by_tool": True,
            "breadth_note": "breadth_measured is corpus share (BROAD >= 5%, MEDIUM 1-5%, NARROW < 1%); "
                            "breadth_opinion_model is the specialist's judgement relative to the concept",
        }
        if resolve_groups and verified:
            out["groups"] = self.resolve_groups(query, [v["code"] for v in verified[:3]],
                                                out["candidate_terms"], usage=usage, profile=profile)
        return out

    def resolve_groups(self, query, subclasses, candidate_terms, usage=None, profile=None, max_candidates=45):
        profile = profile or config.AGENT_PROFILES["CPC_Resolver"]
        cands, seen = [], set()
        terms = [query] + [t for t in (candidate_terms or []) if t][:8]
        for t in terms:
            try:
                r = self.api.cpc_group_search(q=t, subclasses=",".join(subclasses), limit=12)
            except Exception as e:
                log.warning("group search failed for %s: %s", t, e)
                continue
            for g in r.get("results", []):
                if g["cpc_group"] not in seen:
                    seen.add(g["cpc_group"]); cands.append(g)
            if len(cands) >= max_candidates:
                break
        if not cands:
            return {"selected": [], "candidates_considered": 0, "note": "no candidate groups retrieved by title"}
        cand_text = "\n".join(f"{g['cpc_group']} (level {g['level']}, families={g.get('families')}): {g['title']}"
                              for g in cands[:max_candidates])
        resp = llm.converse(profile, [GROUP_SELECT_SYSTEM],
                            [{"role": "user", "content": [{"text": f'Concept: "{query}"\nVerified subclasses: {", ".join(subclasses)}\n\n'
                                                                     f"Candidate groups:\n{cand_text}\n\nSelect the relevant groups and call select_cpc_groups."}]}],
                            tools=[SELECT_TOOL], usage=usage, max_tokens=3000)
        uses = llm.tool_uses(resp["content"])
        selected = []
        if uses:
            for s in uses[0]["input"].get("groups", []):
                code = (s.get("code") or "").upper().replace(" ", "")
                try:
                    d = self.api.cpc_group(code)
                    selected.append({"code": code, "verified": True, "title": d["title"],
                                     "full_title_path": d["full_title_path"], "level": d["level"],
                                     "families_primary": d["families_primary"], "patents_with_code": d["patents_with_code"],
                                     "descendant_count": d["descendant_count"], "reason": s.get("reason"), "role": s.get("role")})
                except Exception as e:
                    selected.append({"code": code, "verified": False, "error": str(getattr(e, "detail", e))[:200],
                                     "reason": s.get("reason")})
        return {"selected": selected, "candidates_considered": len(cands[:max_candidates]),
                "notes": uses[0]["input"].get("notes") if uses else None}
