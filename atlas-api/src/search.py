"""
Builds PostgreSQL full-text queries from an Atlas SearchSpec.

The corpus column patent_fulltext.search_tsv is weighted:
  weight A = title + abstract (title_abs)
  weight B = claims
so a tsquery lexeme suffixed ':A' matches only title/abstract, ':B' only claims.

Boolean model (spec 03_Sub_Agent_2 sections 4.2, 7, 8):
  - terms inside one group are OR'd        (synonyms / variants / alternatives)
  - groups are AND'd                        (distinct required concepts)
  - an optional exclude list is NOT'd       (last resort, must be explicit)
  - a multi-word term becomes an adjacency phrase  (in <-> vitro <-> fertilization)
  - a trailing '*' on a word becomes a prefix match (electrolyt* -> electrolyt:*)
"""
import re
from typing import List, Optional, Tuple

FIELD_WEIGHTS = {"title_abstract": "A", "claims": "B"}

_word_re = re.compile(r"[\w\*]+", re.UNICODE)


def _lexeme(word: str, weights: str) -> str:
    """Render one word as a tsquery lexeme with optional prefix and weight labels."""
    prefix = word.endswith("*")
    w = word.rstrip("*").lower()
    if not w:
        return ""
    # Escape single quotes for the tsquery string literal we build.
    w = w.replace("'", "''")
    if " " in w or "-" in w:
        w = f"'{w}'"
    suffix = ""
    if prefix or weights:
        suffix = ":" + ("*" if prefix else "") + weights
    return w + suffix


def term_to_tsquery(term: str, fields: Optional[List[str]] = None) -> str:
    """One search term -> tsquery fragment. Multi-word -> phrase (<->)."""
    weights = "".join(FIELD_WEIGHTS[f] for f in (fields or []) if f in FIELD_WEIGHTS)
    if set(weights) == set("AB"):
        weights = ""  # both fields == unrestricted
    words = [w for w in _word_re.findall(term) if w.strip("*")]
    lex = [_lexeme(w, weights) for w in words]
    lex = [l for l in lex if l]
    if not lex:
        return ""
    if len(lex) == 1:
        return lex[0]
    return "(" + " <-> ".join(lex) + ")"


def group_to_tsquery(terms: List[str], fields: Optional[List[str]] = None) -> str:
    pieces = [term_to_tsquery(t, fields) for t in terms]
    pieces = [p for p in pieces if p]
    if not pieces:
        return ""
    if len(pieces) == 1:
        return pieces[0]
    return "(" + " | ".join(pieces) + ")"


def spec_to_tsquery(groups: List[List[str]], exclude: Optional[List[str]] = None,
                    fields: Optional[List[str]] = None) -> str:
    """groups AND'd, terms OR'd within a group, exclude NOT'd."""
    gq = [group_to_tsquery(g, fields) for g in groups]
    gq = [g for g in gq if g]
    if not gq:
        raise ValueError("No valid search terms")
    q = " & ".join(gq)
    ex = group_to_tsquery(exclude or [], fields)
    if ex:
        q = f"({q}) & !{ex}"
    return q


def flatten_terms(groups: List[List[str]]) -> List[str]:
    out = []
    for g in groups:
        for t in g:
            t = t.strip()
            if t and t not in out:
                out.append(t)
    return out


def build_filters(cpc_subclasses: Optional[List[str]] = None,
                  cpc_groups: Optional[List[str]] = None,
                  grant_year_from: Optional[int] = None,
                  grant_year_to: Optional[int] = None,
                  legal_status: Optional[List[str]] = None,
                  owner_keys: Optional[List[str]] = None,
                  within_population_id: Optional[str] = None) -> Tuple[str, list]:
    """
    Extra WHERE fragments against alias `pf` (patent_fulltext). Returns (sql, params).
    Every filter is an EXISTS so we never multiply rows.
    """
    sql, params = [], []
    subs = [s.strip().upper() for s in (cpc_subclasses or []) if s.strip()]
    grps = [g.strip().upper() for g in (cpc_groups or []) if g.strip()]
    if subs and grps:
        sql.append("""EXISTS (SELECT 1 FROM patent_cpc pc WHERE pc.patent_id = pf.patent_id
                       AND (pc.cpc_subclass = ANY(%s) OR pc.cpc_group = ANY(%s)))""")
        params += [subs, grps]
    elif subs:
        sql.append("""EXISTS (SELECT 1 FROM patent_cpc pc WHERE pc.patent_id = pf.patent_id
                       AND pc.cpc_subclass = ANY(%s))""")
        params.append(subs)
    elif grps:
        sql.append("""EXISTS (SELECT 1 FROM patent_cpc pc WHERE pc.patent_id = pf.patent_id
                       AND pc.cpc_group = ANY(%s))""")
        params.append(grps)

    if grant_year_from is not None or grant_year_to is not None:
        conds = []
        if grant_year_from is not None:
            conds.append("f.grant_year >= %s")
            params.append(int(grant_year_from))
        if grant_year_to is not None:
            conds.append("f.grant_year <= %s")
            params.append(int(grant_year_to))
        sql.append(f"""EXISTS (SELECT 1 FROM patent_family_members m JOIN families f ON f.family_id = m.family_id
                       WHERE m.patent_id = pf.patent_id AND {' AND '.join(conds)})""")

    if legal_status:
        sql.append("""EXISTS (SELECT 1 FROM legal_status ls WHERE ls.patent_id = pf.patent_id
                       AND ls.status = ANY(%s))""")
        params.append([s.strip().lower() for s in legal_status])

    if owner_keys:
        sql.append("""EXISTS (SELECT 1 FROM patent_family_members m JOIN family_ownership fo ON fo.family_id = m.family_id
                       WHERE m.patent_id = pf.patent_id AND fo.canonical_parent_key = ANY(%s))""")
        params.append([k.strip().lower() for k in owner_keys])

    if within_population_id:
        sql.append("""EXISTS (SELECT 1 FROM atlas_population_members pm WHERE pm.patent_id = pf.patent_id
                       AND pm.population_id = %s)""")
        params.append(within_population_id)

    return (" AND " + " AND ".join(sql)) if sql else "", params


_title_abs_re = re.compile(r"^\s*Title:\s*(.*?)\s*Abstract:\s*(.*)$", re.DOTALL | re.IGNORECASE)


def split_title_abs(title_abs: Optional[str]) -> Tuple[str, str]:
    """Corpus stores 'Title: X. Abstract: Y' in one column; split it."""
    if not title_abs:
        return "", ""
    m = _title_abs_re.match(title_abs)
    if not m:
        return title_abs.strip(), ""
    return m.group(1).strip().rstrip("."), m.group(2).strip()
