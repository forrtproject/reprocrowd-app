"""Stand-in for an LLM CLI in tests. Usage: fake_llm.py MODE; the prompt arrives on stdin.

MODE: ok (valid output), garbage (no JSON), badschema (JSON that fails the schema), fail (exit 3), sleep.
The task is recognised from the prompt text.
"""
import json
import re
import sys
import time

mode = sys.argv[1]
prompt = sys.stdin.read()
schema = json.loads(sys.argv[sys.argv.index("--json-schema") + 1]) if "--json-schema" in sys.argv else None

if mode == "fail":
    print("model overloaded", file=sys.stderr)
    sys.exit(3)
if mode == "sleep":
    time.sleep(30)
if mode == "garbage":
    print("Sorry, I can't help with that.")
    sys.exit(0)

elif "Find the numbers that report **the same result**" in prompt:
    out = {"groups": []} if mode != "badschema" else {"groups": "none"}
elif "Name the paper's **main claims**" in prompt:
    sentence, target = re.search(r"^(S\d+): ", prompt, re.M), re.search(r"^(T\d+): ", prompt, re.M)
    out = {"claims": [{"quotes": [sentence[1]], "direct": [target[1]] if target else [], "context": [], "not_extracted": []}] if sentence else []} if mode != "badschema" else {"claims": "none"}
elif "List the SETTINGS of the analysis steps" in prompt:
    steps = re.findall(r"^- (A\d+) \(", prompt, re.M)
    out = {"settings": [{"steps": steps[-1:], "aspect": "test", "question": "One- or two-sided?", "status": "open", "options": ["two-sided", "one-sided"], "targets": []}]} if mode != "badschema" else {"settings": "none"}
elif "interpretive assessment" in prompt.lower():
    tids = re.findall(r"^- \*\*(T\d+)\*\*", prompt, re.M) or ["T001"]
    ref_match = re.search(r"\[(ex-[^:\]]+):([^\]]+)\]", prompt)
    paper_refs = [{"extraction": ref_match.group(1), "id": ref_match.group(2)}] if ref_match else []
    first = tids[0]
    second = tids[1] if len(tids) > 1 else first
    blocked = "package_status: `blocked`" in prompt or "Computational verdict status: Blocked" in prompt
    out = {
        "overall_assessment": "unassessable_blocked" if blocked else "conclusions_supported_with_caveats",
        "executive_summary": (
            "All targets are blocked because no author code is available."
            if blocked
            else "Core findings largely reproduced, with one unit/scale caveat and one suspected paper typo that do not overturn the main conclusion. <script>alert(1)</script>\n\n"
            "What needs a caveat:\n- Percent versus proportion scaling.\n- A suspected typo in the paper."
        ),
        "claim_assessments": [
            {
                "title": "Blocked claim without author code" if blocked else "Primary discrepancy assessment",
                "target_ids": [first],
                "reproducibility": "blocked_or_unverifiable" if blocked else "not_reproduced",
                "category": "blocked_missing_materials" if blocked else "genuine_numerical_discrepancy",
                "impact": "undetermined" if blocked else "qualifying",
                "affects_headline_conclusion": not blocked,
                "explanation": "Grounded assessment of the first target based on supplied evidence.",
                "paper_refs": paper_refs,
                "evidence": [{"source": "verdict" if blocked else "comparison", "locator": first, "quote": f"Observed evidence for {first}"}],
            }
        ],
        "false_assurance_flags": [] if blocked else [
            {
                "title": "Unit/scale caveat on matching target",
                "target_ids": [second],
                "issue_type": "unit_or_scale",
                "impact": "qualifying",
                "explanation": "Matched numerically at printed precision but requires verifying percent vs proportion scaling.",
                "paper_refs": paper_refs,
                "evidence": [{"source": "comparison", "locator": second, "quote": f"Matched value for {second} needs unit check"}],
            }
        ],
        "paper_error_candidates": [] if blocked else [
            {
                "title": "Suspected reporting discrepancy in prose",
                "target_ids": [first],
                "reported_in_paper": "Printed value contradicts CI/table",
                "evidence_of_error": "Recomputed value matches table and CI while prose prints an inconsistent figure.",
                "impact": "negligible",
                "paper_refs": paper_refs,
                "evidence": [{"source": "paper", "locator": f"{paper_refs[0]['extraction']}:{paper_refs[0]['id']}" if paper_refs else first, "quote": "Reported text excerpt"}],
            }
        ],
        "scope_and_limitations": [
            {
                "topic": "Workflow scope",
                "summary": "Assessment covers only files supplied in this package.",
                "impact": "qualifying",
                "target_ids": [first],
                "paper_refs": paper_refs,
                "evidence": [{"source": "evidence", "locator": "evidence/execution.json", "quote": "Recorded run scope"}],
            }
        ],
    }
    if mode == "badschema":
        out = {"overall_assessment": "not_a_valid_enum"}
    elif mode == "badtarget":
        out["claim_assessments"][0]["target_ids"] = ["T999"]
    elif mode == "badref":
        out["claim_assessments"][0]["paper_refs"] = [{"extraction": "ex-paper-tei", "id": "sec99.p9.s9"}]
elif "descriptive reproducibility check" in prompt.lower():
    prompt_low = prompt.lower()
    is_inventory = "phase 1 (paper-only inventory)" in prompt_low
    is_batch = "phase 2 (analysis batch)" in prompt_low
    is_extras = "phase 2 (cross-cutting extras)" in prompt_low

    passages = re.findall(r"^\[(ex-[^:\]]+):([^\]]+)\]\s*(.+)$", prompt, re.M)
    materials_end = prompt.find("\n---\n") if (is_batch or is_extras) else len(prompt)
    materials = prompt[:materials_end] if materials_end != -1 else prompt
    script_headers = list(re.finditer(r"^### Script: (\S+) \(([^)]+)\).*$", materials, re.M))
    scripts = []
    for idx_h, hm in enumerate(script_headers):
        start = hm.end()
        end = script_headers[idx_h + 1].start() if idx_h + 1 < len(script_headers) else len(materials)
        body = materials[start:end]
        lines = [(int(m.group(1)), m.group(2)) for m in re.finditer(r"^L(\d+): (.*)$", body, re.M)]
        scripts.append((hm.group(1), lines))

    plain = materials.partition("### Full text (")[2]
    for sep in ("\n### Author scripts (cite using exact script path", "\n---\n"):
        if sep in plain:
            plain = plain.partition(sep)[0]
    excerpt = next((line for line in plain.splitlines()[1:] if len(line.strip()) >= 8 and not line.startswith("### Full text")), "")
    first_ex, first_pid, first_ptext = passages[0] if passages else (None, None, excerpt)
    second_ex, second_pid, second_ptext = passages[1] if len(passages) > 1 else (first_ex, first_pid, first_ptext)
    first_path, first_lines = scripts[0] if scripts else ("inputs/analysis.R", [(1, "x <- 1")])
    if first_path.lower().endswith((".rmd", ".qmd")):
        code_lines, fence = [], None
        for ln, txt in first_lines:
            s = txt.strip()
            if fence is None:
                fm = re.match(r"^(`{3,}|~{3,})\s*\{\s*\w+\b[^}]*\}\s*$", s)
                if fm:
                    fence = fm.group(1)
            elif s.startswith(fence) and not s.strip(fence[0]):
                fence = None
            elif s:
                code_lines.append((ln, txt))
    else:
        code_lines = [(ln, txt) for ln, txt in first_lines if txt.strip() and not txt.strip().startswith("# --- cell ")]
    substantive = [(ln, txt) for ln, txt in code_lines if len(txt.strip()) >= 6] or code_lines
    c1_ln, c1_txt = substantive[0] if substantive else (1, "x <- 1")
    c2_ln, c2_txt = substantive[-1] if len(substantive) > 1 else (c1_ln, c1_txt)
    long_line = next((txt.strip() for _, txt in code_lines if len(" ".join(txt.split())) >= 30), c1_txt.strip())

    def _pquote(ex, pid, txt, fallback="Paper description"):
        q = (txt.strip()[:120] if len(txt.strip()) >= 8 else fallback)
        return {"extraction": ex, "passage": pid, "quote": q}

    def _cquote(path, ln, txt):
        return {"path": path, "line_start": ln, "line_end": ln, "quote": txt.strip()[:120] or txt[:120] or "x"}

    summary_text = (
        "Primary model differs from the paper on covariates and alpha threshold. <script>alert(1)</script>\n\n"
        "Key findings:\n"
        "- Region covariate is omitted from the model formula.\n"
        "- Significance threshold is stricter than reported in the paper, and the full summary exceeds five hundred characters to ensure long prose with bullet lists is preserved without truncation: "
        + ("details " * 45).strip()
        + "."
    )
    code_does_var = "Fits the model without the region covariate."
    if mode == "leakline":
        summary_text = f"The script executes {long_line} directly without region."
        code_does_var = f"Runs {long_line} rather than adjusting for region."
    p_ev1 = _pquote(first_ex, first_pid, first_ptext)
    c_ev1 = _cquote(first_path, c1_ln, c1_txt)
    c_ev2 = _cquote(first_path, c2_ln, c2_txt)
    if mode == "nonverbatim":
        p_ev1["quote"] = "Completely paraphrased paper statement that never appears word for word"
        c_ev1["quote"] = "completely_invented_code_call(not_in_file = TRUE)"

    full_analyses = [
        {
            "title": "Primary regression model",
            "paper_description": "Primary statistical model described in the methods.",
            "found_in_code": True,
            "summary": "Implemented in the author script with discrepancies in variables and inference threshold.",
            "dimensions": [
                {
                    "dimension": "variable",
                    "status": "differs",
                    "paper_says": "Includes all reported covariates.",
                    "code_does": code_does_var,
                    "note": "Covariate omitted in model formula.",
                    "paper_evidence": [p_ev1],
                    "code_evidence": [c_ev1],
                },
                {
                    "dimension": "test",
                    "status": "consistent",
                    "paper_says": "Uses the reported regression family.",
                    "code_does": "Uses the matching regression function.",
                    "paper_evidence": [],
                    "code_evidence": [],
                },
                {
                    "dimension": "inference",
                    "status": "differs",
                    "paper_says": "Evaluates significance at alpha = .05.",
                    "code_does": "Applies a stricter significance threshold.",
                    "paper_evidence": [_pquote(second_ex, second_pid, second_ptext)],
                    "code_evidence": [c_ev2],
                },
            ],
            "paper_evidence": [p_ev1],
            "code_evidence": [c_ev1],
        },
        {
            "title": "Unimplemented secondary check",
            "paper_description": "Secondary check described in the text.",
            "found_in_code": False,
            "summary": "No corresponding implementation found in the supplied scripts.",
            "dimensions": [],
            "paper_evidence": [_pquote(second_ex, second_pid, second_ptext)],
            "code_evidence": [],
        },
    ]
    code_only_items = [
        {
            "title": "Unreported sensitivity model",
            "kind": "variant",
            "dimension": "sample",
            "description": "Additional subgroup model present in code but absent from the paper.",
            "code_evidence": [c_ev2],
        }
    ]
    if mode == "badref":
        full_analyses[0]["paper_evidence"] = [{"extraction": "ex-missing", "passage": "sec99.p9.s9", "quote": "Missing passage text"}]
    elif mode == "badpath":
        full_analyses[0]["code_evidence"] = [{"path": "inputs/does_not_exist.R", "line_start": 1, "line_end": 1, "quote": "x <- 1"}]
    elif mode == "badline":
        full_analyses[0]["code_evidence"] = [{"path": first_path, "line_start": 9999, "line_end": 9999, "quote": "x <- 1"}]
    elif mode == "crossfile" and len(scripts) >= 2:
        # Cite a line that exists in script 2, using a quote copied from script 1 (must NOT verify as verbatim!).
        s2_path, s2_lines = scripts[1]
        s2_ln = s2_lines[0][0] if s2_lines else 1
        full_analyses[0]["code_evidence"] = [{"path": s2_path, "line_start": s2_ln, "line_end": s2_ln, "quote": c1_txt.strip()[:120]}]
        full_analyses[0]["dimensions"][0]["code_evidence"] = [{"path": s2_path, "line_start": s2_ln, "line_end": s2_ln, "quote": c1_txt.strip()[:120]}]

    if mode == "badschema":
        out = {"summary": "", "reported_analyses": [{"title": "bad", "found_in_code": True, "code_evidence": []}]}
    elif is_inventory:
        out = {
            "reported_analyses": [
                {
                    "title": a["title"],
                    "paper_description": a["paper_description"],
                    "paper_evidence": [_pquote(first_ex, first_pid, first_ptext)] if i == 0 else [_pquote(second_ex, second_pid, second_ptext)],
                }
                for i, a in enumerate(full_analyses)
            ]
        }
    elif is_batch:
        assigned = [int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt)]
        out = {
            "reported_analyses": [
                {**full_analyses[i], "inventory_index": i}
                for i in assigned
                if 0 <= i < len(full_analyses)
            ]
        }
    elif is_extras:
        out = {
            "summary": summary_text,
            "shared_differences": [],
            "data_corrections": [],
            "code_only": code_only_items,
        }
    else:
        out = {
            "summary": summary_text,
            "reported_analyses": full_analyses,
            "code_only": code_only_items,
        }
elif "Say what each of them can do without" in prompt:
    out = {"targets": [{"id": "sec2", "reason": "only the methods"}], "actions": [{"id": "sec3", "reason": "only results"}]}
    if mode == "badschema":
        out = {"targets": ["sec2"]}
elif "reconciling" in prompt:
    out = {"title": "A Test Paper", "sections": [
        {"title": "Results", "level": 1, "paragraphs": [{"sentences": ["The effect was significant, t(38) = 2.31, p = .026."]}],
         "tables": [{"label": "Table 1", "caption": ["Descriptives."], "rows": [["Group", "M"], ["A", "512.4"]]}]}]}
    if mode == "badschema":
        out = {"sections": [{"title": "x", "paragraphs": [{"sentences": []}]}]}
elif "RESULTS" in prompt and "Group the results into bundles" in prompt:  # the nested recipes
    out = {"bundles": [
        {"key": "B1", "kind": "comparison", "description": "Difference in mean response time, A minus B", "measure": "mean difference",
         "refs": ["sec3.p1.s2"], "numbers": [{"role": "point", "expected": "14.30", "unit": "ms"}]},
        {"key": "B2", "parent": "B1", "kind": "descriptive", "description": "Mean response time in group A", "measure": "mean",
         "refs": ["sec3.p1.s1"], "numbers": [{"role": "point", "expected": "512.40", "unit": "ms"}]},
        {"key": "B3", "parent": "B1", "kind": "descriptive", "description": "Mean response time in group B", "measure": "mean",
         "refs": ["sec3.p1.s1"], "numbers": [{"role": "point", "expected": "498.10", "unit": "ms"}]},
    ], "tables": [{"description": "Group means", "expected": [["Group", "M"], ["A", "512.40"], ["B", "498.10"]], "refs": ["tab1"], "bundle": "B1"}],
        "figures": []}
    if mode == "badschema":
        out = {"targets": []}
elif "RESULTS" in prompt:
    out = {"targets": [
        {"type": "number", "description": "t statistic", "expected": "2.31", "refs": ["sec3.p1.s1"]},
        {"type": "number", "description": "p value", "expected": 0.026, "comparator": "=", "refs": ["sec3.p1.s1"]},
        {"type": "number", "description": "bogus", "expected": 1, "refs": ["sec9.p1.s1"]},
        {"type": "table", "description": "Descriptives", "expected": [["Group", "M"], ["A", "512.4"]], "refs": ["tab1"]},
    ]}
    if mode == "scenario":
        out = {"targets": [
            {"type": "number", "description": "Mean A", "expected": "512.40", "refs": ["sec3.p1.s1"]},
            {"type": "number", "description": "A minus B", "expected": "14.30", "refs": ["sec3.p1.s2"]},
            {"type": "table", "description": "Group means", "expected": [["Group", "M"], ["A", "512.40"], ["B", "498.10"]], "refs": ["tab1"]},
        ]}
    if mode == "badschema":
        out = {"results": []}
elif "ACTIONS" in prompt:
    inputs = re.findall(r"^- (in-[^:]+):", prompt, re.M)
    targets = re.findall(r"^- (T\d+) ", prompt, re.M)
    out = {"actions": [
        {"key": "A1", "kind": "transform", "summary": "Clean the data", "refs": ["sec2.p1.s2"], "inputs": inputs[:1]},
        {"key": "A2", "kind": "analysis", "summary": "Run the t-test", "refs": ["sec2.p1.s1"], "depends_on": ["A1"], "produces": targets if mode == "scenario" else targets[:1]},
        {"key": "A3", "kind": "analysis", "summary": "Depends on the future", "refs": ["sec2.p1.s1"], "depends_on": ["A9"]},
    ]}
    if mode == "scenario":
        out["actions"][0]["summary"] = "Check the supplied group labels"
        out["actions"][1]["summary"] = "Compute group means and A minus B"
else:
    out = {"unexpected": True}
if mode == "structured":  # like claude --output-format json --json-schema: an envelope with structured_output
    assert schema and "$defs" in schema or "properties" in schema, "no usable schema passed"
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "(see structured_output)",
                      "structured_output": out, "schema_title": schema.get("title"),
                      # like Claude Code: the version behind the requested alias, plus its housekeeping model
                      "modelUsage": {"fake-housekeeper": {"outputTokens": 3}, "fake-1-2026": {"outputTokens": 400}}}))
elif mode == "structured-error":
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "ran out of turns"}))
else:
    print("Here you go:\n```json\n" + json.dumps(out) + "\n```")
