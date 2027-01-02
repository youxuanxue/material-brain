"""Tests for Step 2 modular staged extraction, patch merging, and domain_rules injection."""

from __future__ import annotations

import copy
import io
from pathlib import Path

from material_brain import agent, schemas


def _base_doc() -> dict:
    return {
        "title": "Al2O3 涂覆隔膜测试",
        "abstract_zh": "研究 Al2O3 涂层对 PE 隔膜热收缩与倍率性能的影响。",
        "test_systems": [
            {
                "system_id": "ts1",
                "name": "LiFePO4/Li 半电池",
                "system_type": "half_cell",
                "cathode": "LFP",
                "anode": "Li",
                "electrolyte": "1M LiPF6 EC/DMC",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "Al2O3 涂层如何改善热收缩与电化学性能？",
                "design": "对比裸 PE 与 Al2O3 涂覆 PE。",
                "summary": "涂覆显著降低热收缩。",
                "limit_text": "140°C / 1h",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "Bare PE",
                        "role": "对照组",
                        "composition": "16 μm PE",
                    },
                    {
                        "sample_id": "s2",
                        "name": "PE-Al2O3",
                        "role": "实验组",
                        "composition": "PE + Al2O3",
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "45",
                "unit": "%",
                "conditions": "140°C 1h",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["loc1"],
            }
        ],
        "observations": [],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "Al2O3 涂层降低热收缩。",
                "conditions": "140°C 1h",
                "assessment": "supported",
                "assessment_rationale": "表格实测支撑",
                "evidence_basis": "experimental",
                "measurement_ids": ["m1"],
                "locator_ids": ["loc1"],
            }
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "Table 1",
                "quote": "Bare PE showed 45% shrinkage at 140°C.",
                "evidence_role": "supports",
            }
        ],
    }


def test_merge_chart_patch_dedup_remap_filter_and_immutability():
    base = _base_doc()
    base_snapshot = copy.deepcopy(base)

    patch = {
        "locators": [
            {
                "locator_id": "loc1",  # collides with base loc1
                "page": 3,
                "section": "Fig. 2",
                "quote": "Fig. 2 rate capability and SEM.",
                "evidence_role": "supports",
            },
            {
                "locator_id": "loc_bad",
                "page": 0,  # invalid page -> filtered
                "section": "Bad",
                "quote": "bad",
                "evidence_role": "supports",
            },
        ],
        "measurements": [
            {
                # duplicate of m1 (different metric alias, same humanized_metric/value/unit/conditions)
                "measurement_id": "m_dup",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "thermal_shrinkage",
                "value_text": "45",
                "unit": "%",
                "conditions": "140°C 1h",
                "baseline_delta": "",
                "locator_ids": ["loc1"],
            },
            {
                # valid chart measurement with colliding m1 id and missing data_origin
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "5C 放电比容量",
                "value_text": "132",
                "unit": "mAh/g",
                "conditions": "5C（图表读数估算，约值）",
                "baseline_delta": "+20 mAh/g",
                "test_system_id": "ts_missing",  # illegal test_system_id -> stripped
                "locator_ids": ["loc1"],
            },
            {
                # illegal sample_id -> filtered out
                "measurement_id": "m_bad_sample",
                "unit_id": "u1",
                "sample_id": "s999",
                "metric": "孔隙率",
                "value_text": "42",
                "unit": "%",
                "conditions": "",
                "baseline_delta": "",
                "locator_ids": ["loc1"],
            },
        ],
        "observations": [
            {
                "observation_id": "o1",
                "unit_id": "u1",
                "sample_ids": ["s2", "s999"],  # s999 filtered out
                "method": "SEM",
                "observation_object": "coating_layer",
                "summary": "纳米 Al2O3 颗粒均匀覆盖 PE 表面。",
                "locator_ids": ["loc1"],
            }
        ],
        "skipped_figures": ["Fig. 4b 坐标轴模糊无法分辨曲线归属"],
    }
    patch_snapshot = copy.deepcopy(patch)

    assert any("page 须为正整数" in err for err in schemas.validate_chart_patch(patch))
    valid_patch = copy.deepcopy(patch)
    valid_patch["locators"] = valid_patch["locators"][:1]
    assert schemas.validate_chart_patch(valid_patch) == []
    merged = schemas.merge_chart_patch(base, patch)

    # Inputs untouched
    assert base == base_snapshot
    assert patch == patch_snapshot

    # Valid closure after merge
    assert schemas.validate_three_layer(merged) == []

    # Locator remapped deterministically with L_chart_ prefix
    new_locs = [loc for loc in merged["locators"] if loc["locator_id"] != "loc1"]
    assert len(new_locs) == 1
    chart_lid = new_locs[0]["locator_id"]
    assert chart_lid.startswith("L_chart_")

    # Duplicate measurement skipped; valid new measurement remapped with M_chart_ & default data_origin
    assert len(merged["measurements"]) == 2
    added_m = merged["measurements"][1]
    assert added_m["measurement_id"].startswith("M_chart_")
    assert added_m["data_origin"] == "plot_estimated"
    assert added_m["locator_ids"] == [chart_lid]
    assert "test_system_id" not in added_m

    # Observation added with filtered sample_ids
    assert len(merged["observations"]) == 1
    assert merged["observations"][0]["sample_ids"] == ["s2"]
    assert merged["observations"][0]["locator_ids"] == [chart_lid]

    # skipped_figures appended to first study_unit.limit_text
    assert "Fig. 4b 坐标轴模糊无法分辨曲线归属" in merged["study_units"][0]["limit_text"]


def test_merge_insight_patch_updates_unit_replaces_findings_and_preserves_fallback():
    base = _base_doc()
    base_snapshot = copy.deepcopy(base)

    patch = {
        "locators": [
            {
                "locator_id": "loc1",  # collides with base loc1
                "page": 4,
                "section": "Discussion",
                "quote": "High thermal stability arises from ceramic skeleton.",
                "evidence_role": "supports",
            }
        ],
        "study_unit_updates": [
            {
                "unit_id": "u1",
                "evidence_profile": {
                    "control_adequacy": "complete",
                    "repeatability": "replicated_with_error",
                    "variable_control": "single_variable",
                },
                "confounders": "涂覆后总厚度增加 3 μm",
                "missing_params": ["电解液注液量"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",  # collides with base f1 -> F_synth_*
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "陶瓷骨架抑制聚烯烃基膜高温热收缩。",
                "conditions": "140°C",
                "assessment": "supported",
                "assessment_rationale": "结合热收缩与 SEM 形貌支撑",
                "evidence_basis": "experimental",
                "claim_type": "mechanistic_explanation",
                "measurement_ids": ["m1", "m_nonexistent"],
                "locator_ids": ["loc1"],
            },
            {
                # invalid unit_id -> filtered out
                "finding_id": "f_bad",
                "unit_id": "u999",
                "relation_to_l1": "supports",
                "statement": "无效单元结论",
                "conditions": "",
                "assessment": "supported",
                "assessment_rationale": "无",
                "measurement_ids": [],
                "locator_ids": ["loc1"],
            },
        ],
    }

    assert schemas.validate_insight_patch(patch) == []
    merged = schemas.merge_insight_patch(base, patch)
    assert base == base_snapshot
    assert schemas.validate_three_layer(merged) == []

    assert merged["study_units"][0]["evidence_profile"]["control_adequacy"] == "complete"
    assert merged["study_units"][0]["confounders"] == "涂覆后总厚度增加 3 μm"
    assert merged["study_units"][0]["missing_params"] == ["电解液注液量"]

    assert len(merged["findings"]) == 1
    f0 = merged["findings"][0]
    assert f0["finding_id"].startswith("F_synth_")
    assert f0["measurement_ids"] == ["m1"]
    assert f0["locator_ids"][0].startswith("L_synth_")

    # If patch has no valid findings, original findings are preserved
    empty_patch = {"study_unit_updates": [], "findings": [], "locators": []}
    kept = schemas.merge_insight_patch(base, empty_patch)
    assert kept["findings"] == base["findings"]


def _minimal_pdf_bytes() -> bytes:
    """Minimal valid 1-page PDF that pypdfium2/pypdf can parse & render."""
    content = b"BT /F1 12 Tf 72 720 Td (Al2O3 separator 140C shrinkage 5%) Tj ET"
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(content)} >> stream\n".encode()
        + content
        + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    return bytes(out)


def test_staged_pipeline_three_stages_image_control_and_expert_note_skip(tmp_path: Path):
    assert agent.ALLOWED_EXTRACT_MODES == ("staged", "single")
    assert agent.DEFAULT_EXTRACT_MODE == "staged"
    assert set(agent.EXTRACT_MODE_LABELS.keys()) == {"staged", "single"}
    assert list(agent.DEFAULT_AGENT_PROFILES.keys()) == [
        "material_extract",
        "material_chart_extract",
        "material_insight_synth",
        "rd_plan",
        "rd_feedback",
        "material_audit",
        "rd_feedback_audit",
        "material_closure_repair",
    ]

    material = {
        "material_id": "mat-staged-1",
        "domain_code": "separator-coating",
        "material_type": "paper",
        "title": "Staged PDF",
        "file_name": "paper.pdf",
        "file_bytes": _minimal_pdf_bytes(),
    }
    domain_info = {
        "domain_code": "separator-coating",
        "name": "电池隔膜",
        "description": "锂电涂覆隔膜",
        "focus_hints": "热收缩率",
        "standard_metrics": "热收缩率 (%)",
        "formulation_slots": "基膜、填料、粘结剂",
        "domain_rules": "测试正负极归入 test_systems[]；热收缩率必标 MD/TD。",
    }
    settings = {"auto_refine_rounds": 0, "extract_mode": "staged"}

    observed: list[dict] = []
    seq = [0]

    def _staged_runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        sb = tmp_path / f"staged_{seq[0]}"
        seq[0] += 1
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        src = sb / "source"
        has_png = (src / "page_images" / "page-001.png").is_file()
        observed.append(
            {
                "stage": stage,
                "prompt": prompt,
                "has_png": has_png,
                "has_base_draft": (src / "base_draft.json").is_file(),
                "has_merged_draft": (src / "merged_draft.json").is_file(),
            }
        )
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_chart_extract":
            return {
                "measurements": [
                    {
                        "measurement_id": "mc1",
                        "unit_id": "u1",
                        "sample_id": "s2",
                        "metric": "热收缩率",
                        "value_text": "4.5",
                        "unit": "%",
                        "conditions": "140°C 1h（图表读数估算，约值）",
                        "baseline_delta": "-40.5%",
                        "locator_ids": ["loc_fig"],
                    }
                ],
                "observations": [],
                "locators": [
                    {
                        "locator_id": "loc_fig",
                        "page": 1,
                        "section": "Fig. 1",
                        "quote": "PE-Al2O3 shrinkage ~4.5%",
                        "evidence_role": "supports",
                    }
                ],
                "skipped_figures": [],
            }, {"stage": stage}
        if stage == "material_insight_synth":
            return {
                "study_unit_updates": [
                    {
                        "unit_id": "u1",
                        "evidence_profile": {
                            "control_adequacy": "complete",
                            "repeatability": "single_or_unreported",
                            "variable_control": "single_variable",
                        },
                    }
                ],
                "findings": [
                    {
                        "finding_id": "fs1",
                        "unit_id": "u1",
                        "relation_to_l1": "supports",
                        "statement": "陶瓷涂层有效抑制热收缩。",
                        "conditions": "140°C",
                        "assessment": "supported",
                        "assessment_rationale": "表格与图表读数一致",
                        "evidence_basis": "experimental",
                        "measurement_ids": ["m1", "mc1"],
                        "locator_ids": ["loc1"],
                    }
                ],
                "locators": [],
            }, {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.98,
                "recall_rate": 0.96,
                "summary": "staged ok",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    draft, audit, provs = agent.run_material_pipeline(
        material, domain_info, settings, runner=_staged_runner
    )
    assert [o["stage"] for o in observed] == [
        "material_extract",
        "material_chart_extract",
        "material_insight_synth",
        "material_audit",
    ]
    assert observed[0]["has_png"] is False
    assert observed[1]["has_png"] is True
    assert observed[1]["has_base_draft"] is True
    assert observed[2]["has_png"] is False
    assert observed[2]["has_merged_draft"] is True
    assert audit["extract_mode"] == "staged"
    assert len(provs) == 4
    assert len(draft["measurements"]) == 2
    assert draft["measurements"][1]["data_origin"] == "plot_estimated"
    assert draft["findings"][0]["finding_id"] == "fs1"

    # expert_note skips Stage 2 (material_chart_extract) even if file is PDF
    observed.clear()
    expert_mat = {**material, "material_id": "mat-exp", "material_type": "expert_note"}
    _, audit_exp, _ = agent.run_material_pipeline(
        expert_mat, domain_info, settings, runner=_staged_runner
    )
    assert [o["stage"] for o in observed] == [
        "material_extract",
        "material_insight_synth",
        "material_audit",
    ]
    assert audit_exp["extract_mode"] == "staged"

    # single mode runs classic single-stage material_extract with include_images=True
    observed.clear()
    _, audit_single, _ = agent.run_material_pipeline(
        material,
        domain_info,
        settings,
        run_options={"extract_mode": "single"},
        runner=_staged_runner,
    )
    assert [o["stage"] for o in observed] == ["material_extract", "material_audit"]
    assert observed[0]["has_png"] is True
    assert audit_single["extract_mode"] == "single"


def test_domain_rules_injection_and_fallback_in_material_and_rd_plan(tmp_path: Path):
    domain_info = {
        "domain_code": "elastomer-compound",
        "name": "弹性体混炼胶",
        "description": "橡胶配方",
        "focus_hints": "拉伸与压缩永久变形",
        "standard_metrics": "拉伸强度 (MPa)",
        "formulation_slots": "基体生胶、硫化剂、促进剂",
        "domain_rules": "ELASTOMER_RULE_TOKEN: ZnO 与硬脂酸须分列 phr，硫化参数归入 process_params[]。",
    }
    material = {
        "material_id": "mat-rules-1",
        "domain_code": "elastomer-compound",
        "material_type": "experiment_record",
        "title": "Elastomer",
        "parsed_markdown": "# Test\nNR 100 phr",
    }
    # Custom user templates omitting {domain_rules} should still receive fallback section
    settings = {
        "auto_refine_rounds": 0,
        "extract_mode": "staged",
        "agent_profiles": {
            "material_extract": {"prompt_template": "CUSTOM_EXTRACT {domain_name}"},
            "material_insight_synth": {"prompt_template": "CUSTOM_SYNTH {domain_name}"},
            "material_audit": {"prompt_template": "CUSTOM_AUDIT {domain_name}"},
            "rd_plan": {"prompt_template": "CUSTOM_PLAN {domain_name}"},
        },
    }

    seen_prompts: dict[str, str] = {}

    def _capture_runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        seen_prompts[stage] = prompt
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_insight_synth":
            return {"study_unit_updates": [], "findings": [], "locators": []}, {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.99,
                "recall_rate": 0.99,
                "summary": "ok",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage}
        if stage == "rd_plan":
            return {
                "generated_title": "耐老化弹性体配方优化方案",
                "hypothesis": "优化硫化体系可降低压缩永久变形",
                "evidence_citations": [],
                "experimental_matrix": [
                    {
                        "sample_name": "E1",
                        "role": "实验组",
                        "formulation_or_process": "NR 100 phr + ZnO 5 phr",
                        "expected_effect": "提升耐老化",
                    }
                ],
                "test_protocol": "GB/T 528",
                "success_criteria": [
                    {"metric": "拉伸强度", "target": ">= 20", "unit": "MPa", "method": "GB/T 528"}
                ],
                "risk_boundaries": "无",
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    agent.run_material_pipeline(material, domain_info, settings, runner=_capture_runner)
    agent.run_rd_plan_pipeline(
        {"task_id": "t1", "domain_code": "elastomer-compound", "goal_input": "降低压缩永久变形"},
        domain_info,
        [],
        settings,
        runner=_capture_runner,
    )

    for st in ("material_extract", "material_insight_synth", "material_audit", "rd_plan"):
        assert "【领域专属抽取与校验规则】" in seen_prompts[st]
        assert "ELASTOMER_RULE_TOKEN" in seen_prompts[st]

    # When domain_rules is empty, fallback header must NOT be appended
    seen_prompts.clear()
    empty_rules_domain = {**domain_info, "domain_rules": ""}
    agent.run_material_pipeline(material, empty_rules_domain, settings, runner=_capture_runner)
    assert "【领域专属抽取与校验规则】" not in seen_prompts["material_extract"]


def test_merge_chart_patch_handles_none_observations_and_filters_extra_obs_keys():
    base = _base_doc()
    base["observations"] = None
    patch = {
        "locators": [
            {
                "locator_id": "L_c1",
                "page": 2,
                "section": "Fig. 2",
                "quote": "SEM surface",
                "evidence_role": "supports",
            }
        ],
        "measurements": [
            {
                "measurement_id": "M_c1",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "拉伸强度",
                "value_text": "25",
                "unit": "MPa",
                "conditions": "25°C",
                "baseline_delta": "",
                "test_system_id": 123,  # non-string must be stripped
                "locator_ids": ["L_c1"],
            }
        ],
        "observations": [
            {
                "observation_id": "O_c1",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "均匀多孔涂层",
                "test_system_id": "TS_MISSING",
                "unknown_extra_key": "must_be_stripped",
                "locator_ids": ["L_c1"],
            }
        ],
        "skipped_figures": [],
    }
    merged = schemas.merge_chart_patch(base, patch)
    assert schemas.validate_three_layer(merged) == []
    assert len(merged["measurements"]) == 2
    assert "test_system_id" not in merged["measurements"][1]
    assert len(merged["observations"]) == 1
    assert "unknown_extra_key" not in merged["observations"][0]
    assert "test_system_id" not in merged["observations"][0]

    base_no_meas = _base_doc()
    base_no_meas["measurements"] = None
    base_no_meas["findings"] = []
    merged_no_meas = schemas.merge_chart_patch(base_no_meas, patch)
    assert schemas.validate_three_layer(merged_no_meas) == []
    assert len(merged_no_meas["measurements"]) == 1


def test_rd_feedback_and_audit_inject_domain_rules():
    domain_info = {
        "domain_code": "elastomer-compound",
        "name": "弹性体混炼胶",
        "standard_metrics": "拉伸强度 (MPa)",
        "formulation_slots": "基体生胶、硫化剂",
        "domain_rules": "FEEDBACK_RULE_TOKEN: 硫化参数归入 process_params[]。",
    }
    task = {
        "task_id": "MB-RD-0099",
        "domain_code": "elastomer-compound",
        "title": "配方验证",
        "goal_input": "提升拉伸强度",
        "plan_draft": {"generated_title": "方案"},
        "feedback_input": {"notes": "实测 22 MPa", "attachment_markdown": ""},
    }
    settings = {
        "agent_profiles": {
            "rd_feedback": {"prompt_template": "CUSTOM_FB {domain_name}"},
            "rd_feedback_audit": {"prompt_template": "CUSTOM_FB_AUDIT {domain_name}"},
        }
    }
    seen: dict[str, str] = {}

    def _runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        seen[stage] = prompt
        if stage == "rd_feedback":
            return {
                "goal_achieved": "achieved",
                "evaluation_summary": "达标",
                "next_iteration_advice": "继续",
                "new_material": _base_doc(),
            }, {"stage": stage}
        if stage == "rd_feedback_audit":
            return {
                "precision_rate": 0.99,
                "recall_rate": 0.99,
                "summary": "ok",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    agent.run_rd_feedback_pipeline(task, domain_info, settings, runner=_runner)
    for st in ("rd_feedback", "rd_feedback_audit"):
        assert "【领域专属抽取与校验规则】" in seen[st]
        assert "FEEDBACK_RULE_TOKEN" in seen[st]


def test_fast_and_instruction_fallback_to_single_and_patch_invalid_errors(tmp_path: Path):
    import pytest

    domain_info = {
        "domain_code": "separator-coating",
        "name": "电池隔膜",
        "description": "desc",
        "focus_hints": "hints",
        "standard_metrics": "厚度 (μm)",
        "formulation_slots": "基膜",
        "domain_rules": "SEP_RULE_TOKEN",
    }
    material = {
        "material_id": "mat-mode-1",
        "domain_code": "separator-coating",
        "material_type": "paper",
        "title": "Mode Test",
        "parsed_markdown": "## Page 1\ntext",
    }
    settings = {"auto_refine_rounds": 0, "extract_mode": "staged"}

    stages: list[str] = []

    def _single_check_runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        stages.append(stage)
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.99,
                "recall_rate": 0.99,
                "summary": "ok",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    # 1. fast mode defaults to single
    _, audit_fast, _ = agent.run_material_pipeline(
        material,
        domain_info,
        settings,
        run_options={"refine_mode": "fast"},
        runner=_single_check_runner,
    )
    assert stages == ["material_extract", "material_audit"]
    assert audit_fast["extract_mode"] == "single"

    # 2. instruction forces single
    stages.clear()
    _, audit_instr, _ = agent.run_material_pipeline(
        {**material, "three_layer_draft": _base_doc()},
        domain_info,
        settings,
        instruction="修正单位",
        runner=_single_check_runner,
    )
    assert stages == ["material_extract", "material_audit"]
    assert audit_instr["extract_mode"] == "single"

    # 3. CHART_PATCH_INVALID & INSIGHT_PATCH_INVALID error paths
    import pypdfium2 as pdfium

    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    buf = io.BytesIO()
    pdf_doc.save(buf)
    pdf_material = {
        **material,
        "file_name": "p.pdf",
        "file_bytes": buf.getvalue(),
    }

    def _bad_chart_runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_chart_extract":
            return {"measurements": "not-a-list"}, {"stage": stage}
        raise AssertionError(stage)

    with pytest.raises(agent.AgentExecutionError, match="CHART_PATCH_INVALID"):
        agent.run_material_pipeline(pdf_material, domain_info, settings, runner=_bad_chart_runner)

    def _bad_insight_runner(prompt, schema, sandbox_setup, s, *, stage="agent"):
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_chart_extract":
            return {
                "measurements": [],
                "observations": [],
                "locators": [],
                "skipped_figures": [],
            }, {"stage": stage}
        if stage == "material_insight_synth":
            return {"findings": "not-a-list"}, {"stage": stage}
        raise AssertionError(stage)

    with pytest.raises(agent.AgentExecutionError, match="INSIGHT_PATCH_INVALID"):
        agent.run_material_pipeline(pdf_material, domain_info, settings, runner=_bad_insight_runner)


def test_fast_repair_patch_validate_and_merge():
    base = _base_doc()
    base["measurements"].append(
        {
            "measurement_id": "m2",
            "unit_id": "u1",
            "sample_id": "s2",
            "metric": "热收缩率",
            "value_text": "8",
            "unit": "%",
            "conditions": "140°C 1h",
            "baseline_delta": "-37%",
            "data_origin": "table_measured",
            "locator_ids": ["loc1"],
        }
    )
    base["findings"][0]["measurement_ids"] = ["m1", "m2"]
    base_snapshot = copy.deepcopy(base)

    # Validation rejects missing keys / bad types
    assert schemas.validate_fast_repair_patch("not-a-dict")
    assert any("upsert_measurements" in e for e in schemas.validate_fast_repair_patch({}))

    patch = {
        "upsert_locators": [
            {
                "locator_id": "loc1",  # in-place update existing locator page
                "page": 2,
                "section": "Table 1 (updated)",
                "quote": "Bare PE showed 44% shrinkage at 140°C.",
                "evidence_role": "supports",
            },
            {
                "locator_id": "loc_new",
                "page": 5,
                "section": "Fig. 4",
                "quote": "SEM confirmed uniform coating.",
                "evidence_role": "supports",
            },
        ],
        "sample_updates": [
            {
                "unit_id": "u1",
                "sample_id": "s2",
                "composition": "16 μm PE + 2 μm Al2O3",
            }
        ],
        "upsert_measurements": [
            {
                "measurement_id": "m1",  # in-place replace existing m1
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "44",
                "unit": "%",
                "conditions": "140°C 1h",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["loc1"],
            },
            {
                "measurement_id": "m_added",  # brand-new measurement
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "离子电导率",
                "value_text": "1.25",
                "unit": "mS/cm",
                "conditions": "25°C",
                "baseline_delta": "+0.3",
                "data_origin": "table_measured",
                "locator_ids": ["loc_new"],
            },
        ],
        "remove_measurement_ids": ["m2"],  # must also prune m2 from f1.measurement_ids
        "upsert_observations": [
            {
                "observation_id": "o_new",
                "unit_id": "u1",
                "sample_ids": ["s2"],
                "method": "SEM",
                "summary": "涂层均匀致密",
                "locator_ids": ["loc_new"],
            }
        ],
        "remove_observation_ids": [],
        "upsert_findings": [
            {
                "finding_id": "f_new",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "陶瓷涂层提升离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "EIS 实测支撑",
                "evidence_basis": "experimental",
                "measurement_ids": ["m_added", "m2"],  # m2 was removed -> pruned
                "locator_ids": ["loc_new"],
            }
        ],
        "remove_finding_ids": [],
    }
    patch_snapshot = copy.deepcopy(patch)

    assert schemas.validate_fast_repair_patch(patch) == []
    merged = schemas.merge_fast_repair_patch(base, patch)

    # Inputs untouched & closure valid
    assert base == base_snapshot
    assert patch == patch_snapshot
    assert schemas.validate_three_layer(merged) == []

    # Locator loc1 updated in-place and loc_new added
    loc_map = {loc["locator_id"]: loc for loc in merged["locators"]}
    assert loc_map["loc1"]["page"] == 2
    assert "loc_new" in loc_map

    # Sample s2 updated while s1 untouched
    samples = {s["sample_id"]: s for s in merged["study_units"][0]["samples"]}
    assert samples["s2"]["composition"] == "16 μm PE + 2 μm Al2O3"
    assert samples["s1"]["composition"] == "16 μm PE"

    # m1 replaced in-place, m2 removed, m_added appended
    meas_map = {m["measurement_id"]: m for m in merged["measurements"]}
    assert meas_map["m1"]["value_text"] == "44"
    assert "m2" not in meas_map
    assert "m_added" in meas_map

    # Dangling m2 pruned from both existing f1 and new f_new
    fnd_map = {f["finding_id"]: f for f in merged["findings"]}
    assert fnd_map["f1"]["measurement_ids"] == ["m1"]
    assert fnd_map["f_new"]["measurement_ids"] == ["m_added"]
    assert len(merged["observations"]) == 1

    # Edge cases: empty section allowed on locator, invalid evidence_role rejected,
    # empty/malformed sample_updates ignored, whitespace measurement_id normalized,
    # stale dedup key refreshed on in-place update, malformed value_num stripped.
    edge_patch = {
        "upsert_locators": [
            {
                "locator_id": "loc_nosec",
                "page": 6,
                "section": "",
                "quote": "Unsectioned note on page 6.",
                "evidence_role": "supports",
            },
            {
                "locator_id": "loc_bad_role",
                "page": 6,
                "section": "Table 2",
                "quote": "Invalid role should be ignored.",
                "evidence_role": "bogus_role",
            },
        ],
        "sample_updates": [
            {
                "unit_id": "u1",
                "sample_id": "s1",
                "name": "",
                "role": "   ",
                "composition": "",
                "ingredients": [],
                "process_params": ["malformed"],
            }
        ],
        "upsert_measurements": [
            {
                "measurement_id": " m1 ",  # whitespace ID -> normalized to m1
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "43",
                "unit": "%",
                "conditions": "140°C 1h",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "value_num": "not-a-number",  # malformed -> stripped
                "locator_ids": ["loc_nosec"],
            },
            {
                # Old m1 value ("44") re-added as a new measurement must NOT be blocked by stale key
                "measurement_id": "m_oldval",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "44",
                "unit": "%",
                "conditions": "140°C 1h",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["loc_nosec"],
            },
        ],
        "remove_measurement_ids": [],
        "upsert_observations": [],
        "remove_observation_ids": [],
        "upsert_findings": [],
        "remove_finding_ids": [],
    }
    edge_merged = schemas.merge_fast_repair_patch(merged, edge_patch)
    assert schemas.validate_three_layer(edge_merged) == []
    edge_locs = {loc["locator_id"]: loc for loc in edge_merged["locators"]}
    assert "loc_nosec" in edge_locs and edge_locs["loc_nosec"]["section"] == ""
    assert "loc_bad_role" not in edge_locs
    edge_s1 = next(s for s in edge_merged["study_units"][0]["samples"] if s["sample_id"] == "s1")
    assert edge_s1["name"] == "Bare PE"
    assert edge_s1["composition"] == "16 μm PE"
    edge_meas = {m["measurement_id"]: m for m in edge_merged["measurements"]}
    assert "m1" in edge_meas and edge_meas["m1"]["value_text"] == "43"
    assert "value_num" not in edge_meas["m1"]
    assert "m_oldval" in edge_meas and edge_meas["m_oldval"]["value_text"] == "44"


def test_staged_stage1_addendum_and_insight_limit_text(tmp_path: Path):
    base = _base_doc()
    patch = {
        "study_unit_updates": [
            {
                "unit_id": "u1",
                "limit_text": "Fig. 4 曲线已由 Stage 2 补读，仅缺电芯循环寿命数据。",
                "confounders": "涂覆厚度未控",
                "missing_params": ["浆料固含量"],
            }
        ],
        "findings": [],
        "locators": [],
    }
    assert schemas.validate_insight_patch(patch) == []
    merged = schemas.merge_insight_patch(base, patch)
    assert (
        merged["study_units"][0]["limit_text"]
        == "Fig. 4 曲线已由 Stage 2 补读，仅缺电芯循环寿命数据。"
    )
    assert merged["study_units"][0]["confounders"] == "涂覆厚度未控"

    # Verify use_staged=True appends Stage 1 boundary addendum while use_staged=False does not
    captured_prompts: dict[str, str] = {}

    def _run_with_mode(mode: str):
        def _runner(prompt, schema, sandbox_setup, settings, *, stage="agent"):
            sb = tmp_path / f"mode_{mode}_{stage}"
            sb.mkdir(parents=True, exist_ok=True)
            sandbox_setup(sb)
            if stage == "material_extract" and mode not in captured_prompts:
                captured_prompts[mode] = prompt
                return _base_doc(), {"stage": stage}
            if stage == "material_insight_synth":
                return patch, {"stage": stage}
            if stage == "material_audit":
                return {
                    "precision_rate": 0.99,
                    "recall_rate": 0.99,
                    "summary": "ok",
                    "flagged_items": [],
                    "missed_candidates": [],
                }, {"stage": stage}
            raise AssertionError(stage)

        material = {
            "material_id": f"mat-{mode}",
            "domain_code": "battery-separator",
            "title": "Al2O3 隔膜",
            "material_type": "paper",
            "source_pages": [{"page": 1, "text": "Al2O3 separator"}],
            "fulltext_md": "## Page 1\nAl2O3 separator\n",
        }
        domain_info = {
            "domain_code": "battery-separator",
            "name": "锂电隔膜",
            "description": "隔膜",
            "focus_hints": "热收缩率",
            "standard_metrics": "热收缩率 (%)",
            "formulation_slots": "基膜",
        }
        agent.run_material_pipeline(
            material,
            domain_info,
            {"extract_mode": mode, "agent_profiles": {}},
            run_options={"refine_mode": "fast", "extract_mode": mode, "render_images": False},
            runner=_runner,
        )

    _run_with_mode("staged")
    _run_with_mode("single")
    assert "【多阶段 Stage 1 边界约定】" in captured_prompts["staged"]
    assert "严禁" in captured_prompts["staged"]
    assert "【多阶段 Stage 1 边界约定】" not in captured_prompts["single"]


def test_fast_repair_patch_extended_test_systems_units_and_new_sample():
    base = _base_doc()
    patch = {
        "upsert_locators": [
            {
                "locator_id": "loc_ts",
                "page": 4,
                "section": "Experimental",
                "quote": "CR2032 coin cells with NCM811/Li and 1M LiPF6.",
                "evidence_role": "supports",
            }
        ],
        "upsert_test_systems": [
            {
                "system_id": "ts_coin",
                "name": "NCM811||Li 半电池",
                "system_type": "half_cell",
                "cathode": "NCM811",
                "anode": "Li metal",
                "electrolyte": "1M LiPF6 in EC/DMC",
                "test_conditions": "3.0-4.3 V, 25°C",
            }
        ],
        "study_unit_updates": [
            {
                "unit_id": "u1",
                "limit_text": "缺少大倍率长循环数据",
                "confounders": "面载量略有波动",
                "missing_params": ["电解液注液量"],
            }
        ],
        "sample_updates": [
            {
                "unit_id": "u1",
                "sample_id": "s3_ctrl",
                "name": "Commercial Celgard 2400",
                "role": "商用对照",
                "composition": "25 μm PP",
            },
            {
                # Missing name -> must NOT insert
                "unit_id": "u1",
                "sample_id": "s_noname",
                "role": "对照",
            },
            {
                # Unknown unit -> must NOT insert
                "unit_id": "u_missing",
                "sample_id": "s_orphan",
                "name": "Orphan Sample",
            },
        ],
        "upsert_measurements": [
            {
                "measurement_id": "m_s3",
                "unit_id": "u1",
                "sample_id": "s3_ctrl",
                "metric": "循环容量保持率",
                "value_text": "82",
                "value_num": 82.0,
                "unit": "%",
                "conditions": "1C, 200 cycles",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "test_system_id": "ts_coin",
                "locator_ids": ["loc_ts"],
            }
        ],
        "remove_measurement_ids": [],
        "upsert_observations": [],
        "remove_observation_ids": [],
        "upsert_findings": [],
        "remove_finding_ids": [],
    }

    assert schemas.validate_fast_repair_patch(patch) == []
    merged = schemas.merge_fast_repair_patch(base, patch)
    assert schemas.validate_three_layer(merged) == []

    # test_systems upserted and linked by new measurement
    ts_map = {ts["system_id"]: ts for ts in merged["test_systems"]}
    assert "ts_coin" in ts_map
    assert ts_map["ts_coin"]["cathode"] == "NCM811"

    # study_unit_updates applied
    u1 = merged["study_units"][0]
    assert u1["limit_text"] == "缺少大倍率长循环数据"
    assert u1["confounders"] == "面载量略有波动"
    assert u1["missing_params"] == ["电解液注液量"]

    # Missing contrast sample inserted; invalid inserts ignored
    sample_ids = {s["sample_id"] for s in u1["samples"]}
    assert "s3_ctrl" in sample_ids
    assert "s_noname" not in sample_ids
    assert "s_orphan" not in sample_ids

    # Measurement referencing newly inserted sample & test_system succeeded
    m_s3 = next(m for m in merged["measurements"] if m["measurement_id"] == "m_s3")
    assert m_s3["sample_id"] == "s3_ctrl"
    assert m_s3["test_system_id"] == "ts_coin"

    # Validation catches invalid upsert_test_systems / study_unit_updates
    bad_patch = copy.deepcopy(patch)
    bad_patch["upsert_test_systems"] = [{"system_id": "ts1", "name": "x", "system_type": "invalid"}]
    bad_patch["study_unit_updates"] = [{"unit_id": "u1", "missing_params": [123]}]
    errs = schemas.validate_fast_repair_patch(bad_patch)
    assert any("system_type" in e for e in errs)
    assert any("missing_params" in e for e in errs)
