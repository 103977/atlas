"""
Build ONE Word document covering all agents (overview, model profiles, shared prompt layers once,
then a chapter per agent, then the appendices). Reuses the helpers of make_prompt_docs.py, which
also regenerates the per-agent files when imported.

  .venv\\Scripts\\python docs\\make_combined_doc.py   -> docs/prompts_docx/Atlas_Agent_Prompts_All_Agents.docx
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_prompt_docs as M  # noqa: E402  (regenerates per-agent docs as a side effect)
import tools as T  # noqa: E402
from docx.enum.text import WD_BREAK  # noqa: E402
from docx.shared import Pt  # noqa: E402

config, batch_ops, cpc_resolver = M.config, M.batch_ops, M.cpc_resolver


def table(doc, headers, rows):
    t = doc.add_table(rows=1, cols=len(headers)); t.style = "Table Grid"
    for j, h in enumerate(headers):
        c = t.rows[0].cells[j]; c.text = ""; r = c.paragraphs[0].add_run(h); r.bold = True; r.font.size = Pt(9)
    for row in rows:
        cells = t.add_row().cells
        for j, v in enumerate(row):
            cells[j].text = ""; r = cells[j].paragraphs[0].add_run(str(v)); r.font.size = Pt(9)
    doc.add_paragraph()


def page_break(doc):
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


doc = M.new_doc("Atlas Agent Prompts and Models (all agents)", M.SUBTITLE)

doc.add_heading("Contents", level=1)
for ln in ["1. Agents, models and prompt files", "2. Model profiles", "3. Shared prompt layers: 00_Common_Prompt and Runtime Addendum",
           "4. Main Agent", "5. Sub Agent 1", "6. Sub Agent 2 (with CPC resolver prompts)", "7. Sub Agent 3 (with batch screening prompt)",
           "8. Sub Agent 4 (with batch reading prompt)", "9. Sub Agent 5", "10. Sub Agent 6", "11. Sub Agent 7", "12. Appendices A, B, C"]:
    doc.add_paragraph(ln)

doc.add_heading("1. Agents, models and prompt files", level=1)
rows = []
for role, fname, outname, title in M.AGENTS:
    prof = config.AGENT_PROFILES[role]
    extra = {"Sub_Agent_2": " + CPC_Resolver", "Sub_Agent_3": " + EXTRACTION (batch screening)", "Sub_Agent_4": " + EXTRACTION (batch reading)"}.get(role, "")
    rows.append([role, title.split(":")[-1].strip(), prof + extra, M.MODEL_NAMES.get(config.MODEL_PROFILES[prof]["model_id"]),
                 "00_common_prompt.md + 10_runtime_addendum.md" + (" + 11_main_runtime_rules.md" if role == "Main_Agent" else "") + " + " + fname])
table(doc, ["Agent", "Role", "Model profile", "Model", "Prompt layers (files)"], rows)

doc.add_heading("2. Model profiles", level=1)
table(doc, ["Profile", "Model", "Bedrock model ID", "Request settings", "Max output tokens", "Used for"],
      [M.profile_row(p) for p in ("FAST", "BALANCED", "DEEP_REASONING", "EXTRACTION")])
doc.add_paragraph("All models are invoked through Amazon Bedrock in ap-northeast-1 using Japan-resident inference profiles (jp.*). Profiles are "
                  "mapped to model IDs in config.py; prompts never name a model (01_Main_Agent section 2.2). Every agent's system prompt is "
                  "00_Common_Prompt + Runtime Addendum (shared, cached) followed by its role prompt; the Main Agent additionally receives the "
                  "Main Agent runtime rules. The FAST profile is defined but not assigned by default.")

page_break(doc)
doc.add_heading("3. Shared prompt layers (sent to every agent)", level=1)
doc.add_heading("3.1 00_Common_Prompt (verbatim from the v4.0 specification)", level=2)
M.add_markdown(doc, M.COMMON, heading_offset=3)
doc.add_heading("3.2 Runtime Addendum (answers Appendix D for the deployed corpus and tools)", level=2)
M.add_markdown(doc, M.ADDENDUM, heading_offset=3)

chapter = 4
for role, fname, outname, title in M.AGENTS:
    page_break(doc)
    doc.add_heading(f"{chapter}. {title}", level=1); chapter += 1
    profile = config.AGENT_PROFILES[role]
    rows = [M.profile_row(profile)[:4]]
    if role == "Sub_Agent_3":
        rows.append(M.profile_row(config.AGENT_PROFILES["Screening_Batch"])[:4])
    if role == "Sub_Agent_4":
        rows.append(M.profile_row(config.AGENT_PROFILES["Reading_Batch"])[:4])
    if role == "Sub_Agent_2":
        rows.append(M.profile_row(config.AGENT_PROFILES["CPC_Resolver"])[:4])
    doc.add_heading("Model", level=2)
    table(doc, ["Profile", "Model", "Bedrock model ID", "Request settings"], rows)
    if role == "Sub_Agent_3":
        doc.add_paragraph("Agentic modes use the first row. FIRST_SCREENING_EXECUTION, SECOND_SCREENING and REJUDGMENT run programmatically with the second row and the batch prompt below.")
    if role == "Sub_Agent_4":
        doc.add_paragraph("Agentic modes use the first row. CLASSIFICATION_READING and DETAILED_TECHNICAL_READING run programmatically with the second row and the batch prompt below.")
    if role == "Sub_Agent_2":
        doc.add_paragraph("The resolve_cpc tool (propose, verify, retrieve groups, select, verify) uses the second row with the CPC resolver prompts below.")

    doc.add_heading("Prompt assembly and tools", level=2)
    if role == "Main_Agent":
        doc.add_paragraph("System prompt = shared layers (section 3) + Main Agent runtime rules + 01_Main_Agent_Prompt. The user turn carries the case "
                          "snapshot, the stage brief (allowed and blocked transitions), the recent conversation and the new user message.")
    else:
        doc.add_paragraph("System prompt = shared layers (section 3) + the role prompt below. The user turn carries the section-16 task envelope from the "
                          "Main Agent; the agent finishes by calling submit_result with the section-17 return envelope.")
    doc.add_paragraph("Tools: " + ", ".join(T.ROLE_TOOLS[role]) + ".")

    if role == "Main_Agent":
        doc.add_heading("Main Agent runtime rules (deployment-specific)", level=2)
        M.add_markdown(doc, M.MAIN_RULES, heading_offset=3)
    doc.add_heading(f"{fname[:-3]} (verbatim from the v4.0 specification)", level=2)
    M.add_markdown(doc, M.read(fname), heading_offset=3)
    if role == "Sub_Agent_3":
        doc.add_heading("Batch screening system prompt (code-embedded, EXTRACTION profile)", level=2)
        M.add_code(doc, batch_ops.SCREENING_SYSTEM.splitlines())
        doc.add_paragraph("Placeholders {stage_label} and {fields_note} are filled per run; the approved scope and screening criteria version are "
                          "appended. Preceded by 00_Common_Prompt. The model answers with one structured tool call (submit_screening_decisions).")
    if role == "Sub_Agent_4":
        doc.add_heading("Batch reading system prompt (code-embedded, EXTRACTION profile)", level=2)
        M.add_code(doc, batch_ops.READING_SYSTEM.splitlines())
        doc.add_paragraph("The approved scope and taxonomy version (with referenced artifacts) are appended. Preceded by 00_Common_Prompt. "
                          "The model answers with one structured tool call (submit_reading_results).")
    if role == "Sub_Agent_2":
        doc.add_heading("CPC resolver: subclass mapping prompt (code-embedded, CPC_Resolver profile)", level=2)
        M.add_code(doc, cpc_resolver.MAPPING_SYSTEM.splitlines())
        doc.add_paragraph("The complete official CPC subclass list (683 codes with corpus counts and measured breadth) is appended as a cached block; "
                          "every proposed code is verified against the reference table before use.")
        doc.add_heading("CPC resolver: group selection prompt", level=2)
        M.add_code(doc, cpc_resolver.GROUP_SELECT_SYSTEM.splitlines())

page_break(doc)
doc.add_heading(f"{chapter}. Appendices (reference)", level=1)
for ttl, txt in (("Appendix A: Example Main-to-Sub-Agent task", M.APPX_A), ("Appendix B: Standard user approval options", M.APPX_B),
                 ("Appendix C: Recommended storage schemas", M.APPX_C)):
    doc.add_heading(ttl, level=2)
    M.add_markdown(doc, txt, heading_offset=3)

out = os.path.join(M.OUT, "Atlas_Agent_Prompts_All_Agents.docx")
doc.save(out)
print("wrote", os.path.basename(out), os.path.getsize(out), "bytes")
