"""
Generate one Word document per agent (Main Agent + Sub Agents 1-7) with the exact prompt layers the
deployed atlas-agent-ipl Lambda sends to Bedrock, plus the model used for each agent.

  .venv\\Scripts\\python docs\\make_prompt_docs.py          -> docs/prompts_docx/*.docx + Atlas_Agent_Prompts.zip

Sources of truth: src/prompts/*.md (verbatim v4.0 spec text + runtime addenda), src/config.py (models),
src/batch_ops.py and src/cpc_resolver.py (embedded system prompts for batch and CPC calls).
"""
import datetime as dt
import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, SRC)
os.environ.setdefault("AWS_REGION", "ap-northeast-1")

import config                      # noqa: E402
import batch_ops                   # noqa: E402
import cpc_resolver                # noqa: E402
from docx import Document          # noqa: E402
from docx.enum.text import WD_ALIGN_PARAGRAPH  # noqa: E402
from docx.shared import Pt, RGBColor  # noqa: E402

OUT = os.path.join(HERE, "prompts_docx")
os.makedirs(OUT, exist_ok=True)
PROMPTS = os.path.join(SRC, "prompts")
TODAY = dt.date.today().isoformat()

MODEL_NAMES = {
    "jp.anthropic.claude-haiku-5-5": "Claude Haiku 5.5 (Japan inference profile)",
    "jp.anthropic.claude-sonnet-4-6": "Claude Sonnet 4.6 (Japan inference profile)",
    "jp.anthropic.claude-opus-5-5": "Claude Opus 5.5 (Japan inference profile)",
}
PROFILE_NOTES = {
    "FAST": "Formatting, clear classification, short summaries. Adaptive thinking on by default.",
    "BALANCED": "Ordinary expansion, first-stage screening, general extraction. Adaptive thinking enabled explicitly.",
    "DEEP_REASONING": "Search strategy, boundary records, complex claims, taxonomy integration, analysis. Effort = high.",
    "EXTRACTION": "Structured batch extraction (screening / reading). Same Sonnet model with thinking off so the whole "
                  "output budget goes to the structured tool call; 24,000 output tokens; batches run 4 in parallel.",
}


def read(name):
    with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
        return f.read()


def profile_row(profile):
    p = config.MODEL_PROFILES[profile]
    mid = p["model_id"]
    return [profile, MODEL_NAMES.get(mid, mid), mid, str(p.get("extra") or "default"), str(p["max_tokens"]), PROFILE_NOTES.get(profile, "")]


# ── markdown -> docx (headings, bullets, numbered lists, code fences, tables, paragraphs) ─────────
def add_code(doc, lines):
    for ln in lines:
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.left_indent = Pt(12)
        r = p.add_run(ln if ln else " ")
        r.font.name = "Consolas"
        r.font.size = Pt(8.5)
        r.font.color.rgb = RGBColor(0x1F, 0x2A, 0x44)


def add_table(doc, rows):
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
    cells = [c for c in cells if not all(re.fullmatch(r":?-{2,}:?", x or "---") for x in c)]
    if not cells:
        return
    ncol = max(len(r) for r in cells)
    t = doc.add_table(rows=len(cells), cols=ncol)
    t.style = "Table Grid"
    for i, r in enumerate(cells):
        for j in range(ncol):
            cell = t.cell(i, j)
            cell.text = ""
            run = cell.paragraphs[0].add_run(r[j] if j < len(r) else "")
            run.font.size = Pt(9)
            if i == 0:
                run.bold = True
    doc.add_paragraph()


def add_inline(paragraph, text):
    """Render **bold** and `code` spans."""
    for part in re.split(r"(\*\*[^*]+\*\*|`[^`]+`)", text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            paragraph.add_run(part[2:-2]).bold = True
        elif part.startswith("`") and part.endswith("`"):
            r = paragraph.add_run(part[1:-1]); r.font.name = "Consolas"; r.font.size = Pt(9.5)
        else:
            paragraph.add_run(part)


def add_markdown(doc, md, heading_offset=1):
    lines = md.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            j = i + 1
            block = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                block.append(lines[j]); j += 1
            add_code(doc, block); i = j + 1; continue
        if ln.strip().startswith("|"):
            j = i
            rows = []
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(lines[j]); j += 1
            add_table(doc, rows); i = j; continue
        m = re.match(r"^(#{1,6})\s+(.*)", ln)
        if m:
            level = min(len(m.group(1)) + heading_offset - 1, 6)
            doc.add_heading(re.sub(r"[`*]", "", m.group(2)).strip(), level=level); i += 1; continue
        if re.match(r"^\s*[-*]\s+", ln):
            p = doc.add_paragraph(style="List Bullet"); add_inline(p, re.sub(r"^\s*[-*]\s+", "", ln)); i += 1; continue
        if re.match(r"^\s*\d+\.\s+", ln):
            p = doc.add_paragraph(style="List Number"); add_inline(p, re.sub(r"^\s*\d+\.\s+", "", ln)); i += 1; continue
        if ln.strip().startswith(">"):
            p = doc.add_paragraph(); p.paragraph_format.left_indent = Pt(18); add_inline(p, ln.strip().lstrip("> ").strip()); i += 1; continue
        if ln.strip() in ("---", "***"):
            i += 1; continue
        if not ln.strip():
            i += 1; continue
        p = doc.add_paragraph(); add_inline(p, ln.strip()); i += 1


# ── document assembly ─────────────────────────────────────────────────────────
def new_doc(title, subtitle):
    doc = Document()
    st = doc.styles["Normal"]; st.font.name = "Calibri"; st.font.size = Pt(10.5)
    h = doc.add_heading(title, level=0)
    h.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p = doc.add_paragraph(); r = p.add_run(subtitle); r.italic = True; r.font.size = Pt(9.5)
    return doc


def model_section(doc, rows, intro):
    doc.add_heading("Model used", level=1)
    doc.add_paragraph(intro)
    t = doc.add_table(rows=1, cols=6); t.style = "Table Grid"
    for j, h in enumerate(["Profile", "Model", "Bedrock model ID", "Request settings", "Max output tokens", "Used for"]):
        c = t.rows[0].cells[j]; c.text = ""; rr = c.paragraphs[0].add_run(h); rr.bold = True; rr.font.size = Pt(9)
    for row in rows:
        cells = t.add_row().cells
        for j, v in enumerate(row):
            cells[j].text = ""; rr = cells[j].paragraphs[0].add_run(v); rr.font.size = Pt(9)
    doc.add_paragraph()
    doc.add_paragraph("Profiles are mapped to Bedrock model IDs in config.py (environment variables MODEL_FAST / MODEL_BALANCED / "
                      "MODEL_DEEP / MODEL_EXTRACTION, DEEP_EFFORT). Prompts never name a model, as required by 01_Main_Agent section 2.2. "
                      "Prompt caching is applied after the stable system layers.")


def layer_section(doc, number, title, text, note):
    doc.add_heading(f"Prompt layer {number}: {title}", level=1)
    if note:
        p = doc.add_paragraph(); r = p.add_run(note); r.italic = True; r.font.size = Pt(9.5)
    add_markdown(doc, text, heading_offset=2)


COMMON = read("00_common_prompt.md")
ADDENDUM = read("10_runtime_addendum.md")
MAIN_RULES = read("11_main_runtime_rules.md")
APPX_A, APPX_B, APPX_C = read("90_appendix_a_example_task.md"), read("91_appendix_b_approval_options.md"), read("92_appendix_c_storage_schemas.md")

AGENTS = [
    ("Main_Agent", "01_main_agent_prompt.md", "Atlas_01_Main_Agent", "Main Agent (orchestrator, sole user-facing agent)"),
    ("Sub_Agent_1", "02_sub_agent_1_prompt.md", "Atlas_02_Sub_Agent_1", "Sub Agent 1: input understanding and scope structuring"),
    ("Sub_Agent_2", "03_sub_agent_2_prompt.md", "Atlas_03_Sub_Agent_2", "Sub Agent 2: preliminary search and search strategy design"),
    ("Sub_Agent_3", "04_sub_agent_3_prompt.md", "Atlas_04_Sub_Agent_3", "Sub Agent 3: full search and first/second-stage screening"),
    ("Sub_Agent_4", "05_sub_agent_4_prompt.md", "Atlas_05_Sub_Agent_4", "Sub Agent 4: patent reading, evidence extraction and classification"),
    ("Sub_Agent_5", "06_sub_agent_5_prompt.md", "Atlas_06_Sub_Agent_5", "Sub Agent 5: integrated patent, company and technology analysis"),
    ("Sub_Agent_6", "07_sub_agent_6_prompt.md", "Atlas_07_Sub_Agent_6", "Sub Agent 6: company, market and product research"),
    ("Sub_Agent_7", "08_sub_agent_7_prompt.md", "Atlas_08_Sub_Agent_7", "Sub Agent 7: non-patent literature research"),
]

SUBTITLE = (f"Atlas Agent Orchestration Prompts v4.0 (English edition, 2026-10-15) as deployed in AWS Lambda atlas-agent-ipl "
            f"(prompt_version {config.PROMPT_VERSION}). Generated {TODAY} from the deployed source files. Otsuka Holdings IP Landscape.")

written = []
for role, fname, outname, title in AGENTS:
    doc = new_doc(title, SUBTITLE)
    profile = config.AGENT_PROFILES[role]
    rows = [profile_row(profile)]
    intro = f"This agent runs on model profile {profile}."
    if role == "Sub_Agent_3":
        rows.append(profile_row(config.AGENT_PROFILES["Screening_Batch"]))
        intro += (" The agentic modes (FULL_SEARCH_AND_POPULATION, FIRST_SCREENING_TRIAL, QUALITY_REVIEW, revisions) use the first row. "
                  "The batch modes FIRST_SCREENING_EXECUTION, SECOND_SCREENING and REJUDGMENT run programmatically with the EXTRACTION profile "
                  "(second row) and the batch system prompt in layer 4.")
    if role == "Sub_Agent_4":
        rows.append(profile_row(config.AGENT_PROFILES["Reading_Batch"]))
        intro += (" The agentic modes (RESOLVE_SCREENING_HOLD, REPRESENTATIVE_PATENT_SUMMARY, IMPORTANT_PATENT_SUPPORT, TAXONOMY_REVIEW) use the first row. "
                  "CLASSIFICATION_READING and DETAILED_TECHNICAL_READING run programmatically with the EXTRACTION profile (second row) and the batch "
                  "system prompt in layer 4.")
    if role == "Sub_Agent_2":
        rows.append(profile_row(config.AGENT_PROFILES["CPC_Resolver"]))
        intro += (" The CPC resolver tool it calls (propose, verify, retrieve groups, select, verify) uses the CPC_Resolver profile (second row) "
                  "with the prompts in layer 4.")
    model_section(doc, rows, intro)

    doc.add_heading("How the prompt is assembled at runtime", level=1)
    if role == "Main_Agent":
        doc.add_paragraph("System prompt = 00_Common_Prompt + Runtime Addendum + Main Agent runtime rules (one cached block), then 01_Main_Agent_Prompt "
                          "(second cached block). The user turn carries a JSON snapshot of the case (stage, approved and pending versions, approvals, "
                          "populations, screening counts, artifacts, usage), a stage brief listing allowed and blocked transitions, the recent "
                          "conversation, and the new user message. Tools: get_case_summary, get_artifact, list_artifacts, list_versions, get_version, "
                          "approve_version, record_approval, set_stage, update_case, register_web_domains, run_sub_agent, get_population, "
                          "screening_counts, list_screening, store_artifact.")
    else:
        doc.add_paragraph("System prompt = 00_Common_Prompt + Runtime Addendum (one cached block), then the role prompt (second cached block). "
                          "The user turn carries the section-16 task envelope from the Main Agent (task_id, operation_mode, purpose, current_stage, "
                          "approved_versions, input_scope, inputs, task_prompt, completion_criteria, required_output, available_tools, budget). "
                          "The agent works with its tools and finishes by calling submit_result with the section-17 return envelope.")
        import tools as T
        doc.add_paragraph("Tools available to this agent: " + ", ".join(T.ROLE_TOOLS[role]) + ".")

    layer_section(doc, 1, "00_Common_Prompt (verbatim from the v4.0 specification)", COMMON, None)
    layer_section(doc, 2, "Runtime Addendum (answers Appendix D for the deployed corpus and tools)", ADDENDUM, None)
    if role == "Main_Agent":
        layer_section(doc, 3, "Main Agent runtime rules (deployment-specific)", MAIN_RULES, None)
        layer_section(doc, 4, "01_Main_Agent_Prompt (verbatim from the v4.0 specification)", read(fname), None)
        layer_section(doc, 5, "Appendix B: Standard user approval options (reference)", APPX_B, None)
    else:
        layer_section(doc, 3, f"{fname[:-3]} (verbatim from the v4.0 specification)", read(fname), None)
        if role == "Sub_Agent_3":
            layer_section(doc, 4, "Batch screening system prompt (FIRST_SCREENING_EXECUTION / SECOND_SCREENING / REJUDGMENT)",
                          "```text\n" + batch_ops.SCREENING_SYSTEM + "\n```\n\nPlaceholders: {stage_label} = first-stage (title/abstract) | second-stage (claims included) | re-judgment; "
                          "{fields_note} states whether claims are provided. The approved scope and the approved screening criteria version are appended "
                          "after this text. Preceded by 00_Common_Prompt. The model must answer with one structured tool call (submit_screening_decisions).",
                          "Embedded in batch_ops.py; sent with the EXTRACTION profile.")
        if role == "Sub_Agent_4":
            layer_section(doc, 4, "Batch reading system prompt (CLASSIFICATION_READING / DETAILED_TECHNICAL_READING)",
                          "```text\n" + batch_ops.READING_SYSTEM + "\n```\n\nThe approved scope and the approved taxonomy version (with referenced artifacts) are appended "
                          "after this text. Preceded by 00_Common_Prompt. The model must answer with one structured tool call (submit_reading_results).",
                          "Embedded in batch_ops.py; sent with the EXTRACTION profile.")
        if role == "Sub_Agent_2":
            layer_section(doc, 4, "CPC resolver prompts (tool resolve_cpc)",
                          "### Subclass mapping (specialist proposes codes; each code is then verified against the reference table)\n```text\n"
                          + cpc_resolver.MAPPING_SYSTEM + "\n```\nThe complete official CPC subclass list (683 codes with corpus counts and measured breadth) is appended as a cached block.\n\n"
                          "### Group selection (candidates retrieved by title similarity inside the verified subclasses)\n```text\n"
                          + cpc_resolver.GROUP_SELECT_SYSTEM + "\n```\n",
                          "Embedded in cpc_resolver.py; sent with the CPC_Resolver profile.")
        layer_section(doc, 5, "Appendix A: Example Main-to-Sub-Agent task (reference)", APPX_A, None)
        if role in ("Sub_Agent_3", "Sub_Agent_4", "Sub_Agent_5", "Sub_Agent_6", "Sub_Agent_7"):
            layer_section(doc, 6, "Appendix C: Storage schemas (reference)", APPX_C, None)

    path = os.path.join(OUT, f"{outname}_Prompt.docx")
    doc.save(path); written.append(path)
    print("wrote", os.path.basename(path), os.path.getsize(path), "bytes")

# ── overview document ─────────────────────────────────────────────────────────
doc = new_doc("Atlas agents: overview of prompts and models", SUBTITLE)
doc.add_heading("Agents, models and prompt files", level=1)
t = doc.add_table(rows=1, cols=5); t.style = "Table Grid"
for j, h in enumerate(["Agent", "Role", "Model profile", "Model", "Prompt layers (file)"]):
    c = t.rows[0].cells[j]; c.text = ""; rr = c.paragraphs[0].add_run(h); rr.bold = True; rr.font.size = Pt(9)
for role, fname, outname, title in AGENTS:
    prof = config.AGENT_PROFILES[role]
    extra = {"Sub_Agent_2": " + CPC_Resolver (" + MODEL_NAMES.get(config.MODEL_PROFILES[config.AGENT_PROFILES['CPC_Resolver']]['model_id']) + ")",
             "Sub_Agent_3": " + EXTRACTION for batch screening", "Sub_Agent_4": " + EXTRACTION for batch reading"}.get(role, "")
    cells = t.add_row().cells
    vals = [role, title.split(":")[-1].strip(), prof + extra, MODEL_NAMES.get(config.MODEL_PROFILES[prof]["model_id"]),
            "00_common_prompt.md + 10_runtime_addendum.md" + (" + 11_main_runtime_rules.md" if role == "Main_Agent" else "") + " + " + fname]
    for j, v in enumerate(vals):
        cells[j].text = ""; rr = cells[j].paragraphs[0].add_run(v); rr.font.size = Pt(9)
doc.add_paragraph()
doc.add_heading("Model profiles", level=1)
t = doc.add_table(rows=1, cols=6); t.style = "Table Grid"
for j, h in enumerate(["Profile", "Model", "Bedrock model ID", "Request settings", "Max output tokens", "Used for"]):
    c = t.rows[0].cells[j]; c.text = ""; rr = c.paragraphs[0].add_run(h); rr.bold = True; rr.font.size = Pt(9)
for prof in ("FAST", "BALANCED", "DEEP_REASONING", "EXTRACTION"):
    cells = t.add_row().cells
    for j, v in enumerate(profile_row(prof)):
        cells[j].text = ""; rr = cells[j].paragraphs[0].add_run(v); rr.font.size = Pt(9)
doc.add_paragraph()
doc.add_paragraph("All models are invoked through Amazon Bedrock in ap-northeast-1 using Japan-resident inference profiles (jp.*). "
                  "The FAST profile is defined but not assigned to any agent by default.")
doc.add_heading("Design philosophy (from the specification)", level=1)
add_markdown(doc, read("00_intro_design_philosophy.md"), heading_offset=2)
path = os.path.join(OUT, "Atlas_00_Agents_Overview.docx"); doc.save(path); written.insert(0, path)
print("wrote", os.path.basename(path), os.path.getsize(path), "bytes")

zpath = os.path.join(HERE, "Atlas_Agent_Prompts.zip")
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
    for p in written:
        z.write(p, os.path.basename(p))
print("zip:", zpath, os.path.getsize(zpath), "bytes")
