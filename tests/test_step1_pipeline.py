"""Behavior tests for Step 1 pipeline upgrades: evidence_profile, severity, semantic gate, fast repair, and RD plan TSVs."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from material_brain import agent, schemas


def _base_doc() -> dict:
    return {
        "title": "Al2O3 涂覆 PE 隔膜性能研究",
        "abstract_zh": "研究 Al2O3 涂层对 PE 隔膜热收缩与离子电导率的影响。",
        "test_systems": [
            {
                "system_id": "ts1",
                "name": "SS|Sep|SS 对称电池",
                "system_type": "ionic_conductivity_cell",
                "cathode": "SS",
                "anode": "SS",
                "electrolyte": "1M LiPF6 EC/DMC",
                "test_conditions": "25°C, EIS",
                "missing_info": "",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "Al2O3 涂层如何影响热收缩与离子电导率？",
                "design": "对比 Bare PE 与 PE-Al2O3。",
                "summary": "涂层显著降低热收缩并保持高离子电导率。",
                "limit_text": "仅测试 140°C",
                "confounders": "涂层厚度存在 ±0.5 μm 波动",
                "missing_params": ["涂布固含量"],
                "evidence_profile": {
                    "control_adequacy": "complete",
                    "repeatability": "replicated_with_error",
                    "variable_control": "single_variable",
                },
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "Bare PE",
                        "role": "对照",
                        "composition": "16 μm PE",
                        "ingredients": [
                            {
                                "name": "PE",
                                "role": "基膜",
                                "amount_text": "16",
                                "unit": "μm",
                                "is_variable": False,
                            }
                        ],
                    },
                    {
                        "sample_id": "s2",
                        "name": "PE-Al2O3",
                        "role": "实验组",
                        "composition": "PE + Al2O3 (4 μm)",
                        "ingredients": [
                            {
                                "name": "PE",
                                "role": "基膜",
                                "amount_text": "16",
                                "unit": "μm",
                                "is_variable": False,
                            },
                            {
                                "name": "Al2O3",
                                "role": "功能填料",
                                "amount_text": "4",
                                "unit": "μm",
                                "is_variable": True,
                            },
                        ],
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "离子电导率",
                "value_text": "1.25",
                "value_num": 1.25,
                "is_approx": False,
                "uncertainty": "±0.05",
                "replicates": "n=3",
                "unit": "mS/cm",
                "conditions": "25°C, EIS",
                "baseline_delta": "+0.30 mS/cm",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "EIS 体积电阻换算",
                "test_system_id": "ts1",
                "metric_direction": "higher_is_better",
                "locator_ids": ["l1"],
            }
        ],
        "observations": [
            {
                "observation_id": "o1",
                "unit_id": "u1",
                "sample_ids": ["s2"],
                "method": "SEM",
                "observation_object": "coating_layer",
                "summary": "纳米 Al2O3 颗粒均匀分散形成多孔陶瓷层。",
                "conditions": "表面形貌 5 kV",
                "locator_ids": ["l1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "多孔 Al2O3 陶瓷层提升浸润性从而改善离子电导率。",
                "conditions": "25°C",
                "claim_type": "experimental_finding",
                "evidence_basis": "experimental",
                "assessment": "supported",
                "assessment_rationale": "EIS 实测与 SEM 形貌共同支撑。",
                "applicable_scope": "25°C 液态电解液体系",
                "confounder_note": "高载量下可能增加界面阻抗",
                "measurement_ids": ["m1"],
                "observation_ids": ["o1"],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 3,
                "section": "3.2",
                "quote": "PE-Al2O3 achieved 1.25 mS/cm at 25 °C.",
                "evidence_role": "supports",
            }
        ],
    }


def test_evidence_profile_and_audit_severity_schemas():
    assert schemas.EVIDENCE_PROFILE_KEYS == (
        "control_adequacy",
        "repeatability",
        "variable_control",
    )
    assert set(schemas.EVIDENCE_PROFILE_LABELS.keys()) == set(schemas.EVIDENCE_PROFILE_KEYS)
    assert schemas.AUDIT_SEVERITY_VALUES == ("P0_fact_error", "P1_key_omission", "P2_minor")
    assert set(schemas.AUDIT_SEVERITY_LABELS.keys()) == set(schemas.AUDIT_SEVERITY_VALUES)

    doc = _base_doc()
    assert schemas.validate_three_layer(doc) == []

    # Backward compatible when evidence_profile is omitted
    doc_no_ep = copy.deepcopy(doc)
    del doc_no_ep["study_units"][0]["evidence_profile"]
    assert schemas.validate_three_layer(doc_no_ep) == []

    # Reject invalid evidence_profile enum or unknown key
    bad_ep = copy.deepcopy(doc)
    bad_ep["study_units"][0]["evidence_profile"]["control_adequacy"] = "invalid_val"
    assert any(
        "evidence_profile.control_adequacy" in e for e in schemas.validate_three_layer(bad_ep)
    )

    bad_ep_key = copy.deepcopy(doc)
    bad_ep_key["study_units"][0]["evidence_profile"]["unknown_key"] = "x"
    assert any("evidence_profile" in e for e in schemas.validate_three_layer(bad_ep_key))

    # Audit report severity validation
    valid_audit = {
        "precision_rate": 0.95,
        "recall_rate": 0.92,
        "summary": "核验通过",
        "flagged_items": [
            {
                "target_id": "m1",
                "issue": "单位误写",
                "page": 2,
                "suggested_fix": "改为 mS/cm",
                "severity": "P0_fact_error",
            }
        ],
        "missed_candidates": [
            {
                "description": "漏抽 Fig.3 曲线终点",
                "page": 4,
                "quote": "Fig. 3",
                "severity": "P1_key_omission",
            }
        ],
    }
    assert schemas.validate_audit_report(valid_audit) == []

    # Backward compatible when severity is omitted
    legacy_audit = copy.deepcopy(valid_audit)
    del legacy_audit["flagged_items"][0]["severity"]
    del legacy_audit["missed_candidates"][0]["severity"]
    assert schemas.validate_audit_report(legacy_audit) == []

    bad_audit = copy.deepcopy(valid_audit)
    bad_audit["missed_candidates"][0]["severity"] = "P9_unknown"
    assert any("severity" in e for e in schemas.validate_audit_report(bad_audit))


def test_diagnose_step_a_quality_blocking_rules():
    clean = _base_doc()
    diag = schemas.diagnose_step_a_quality(clean, material_type="paper")
    assert diag["ok"] is True
    assert diag["blocking"] == []
    assert diag["warnings"] == []

    # 1. author_speculation rated supported/supported_limited
    d1 = copy.deepcopy(clean)
    d1["findings"][0]["claim_type"] = "author_speculation"
    d1["findings"][0]["assessment"] = "supported_limited"
    r1 = schemas.diagnose_step_a_quality(d1)
    assert r1["ok"] is False
    assert len(r1["blocking"]) == 1
    assert r1["blocking"][0] in r1["warnings"]

    # 2. experimental without measurement_ids and observation_ids
    d2 = copy.deepcopy(clean)
    d2["findings"][0]["measurement_ids"] = []
    d2["findings"][0]["observation_ids"] = []
    r2 = schemas.diagnose_step_a_quality(d2)
    assert r2["ok"] is False
    assert len(r2["blocking"]) == 1
    assert r2["blocking"][0] in r2["warnings"]

    # 3. Dimensional contradiction: ionic_conductivity with pure conductance unit (S/mS/μS)
    d3 = copy.deepcopy(clean)
    d3["measurements"][0]["metric"] = "ionic_conductivity"
    d3["measurements"][0]["unit"] = "mS"
    r3 = schemas.diagnose_step_a_quality(d3)
    assert r3["ok"] is False
    assert any("量纲矛盾" in b for b in r3["blocking"])
    assert r3["blocking"][0] in r3["warnings"]

    # 4. Object mutual exclusion: coating_layer observation includes bare control sample
    d4 = copy.deepcopy(clean)
    d4["observations"][0]["sample_ids"] = ["s1", "s2"]
    r4 = schemas.diagnose_step_a_quality(d4)
    assert r4["ok"] is False
    assert any("coating_layer" in b and "s1" in b for b in r4["blocking"])
    assert r4["blocking"][0] in r4["warnings"]


def test_diagnose_step_a_quality_sample_dedup_and_substrate_graph_warning():
    doc = _base_doc()
    # Add ingredient properties to s1 and duplicate s1 into a second study_unit
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "PE",
            "role": "基膜",
            "grade": "",
            "amount_text": "16",
            "unit": "μm",
            "is_variable": False,
            "properties": [{"prop": "thickness", "value_text": "16", "unit": "μm"}],
        }
    ]
    unit2 = copy.deepcopy(doc["study_units"][0])
    unit2["unit_id"] = "u2"
    unit2["ordinal"] = 2
    doc["study_units"].append(unit2)

    diag = schemas.diagnose_step_a_quality(doc)
    # s1 and s2 appear in both u1 and u2 -> deduplicated count is 2, not 4
    assert diag["stats"]["samples_count"] == 2
    assert diag["stats"]["ingredient_properties_count"] == 1

    # Purely structural graph check (no bare/control keywords in sample name/role)
    doc_graph = _base_doc()
    doc_graph["study_units"][0]["samples"][0]["name"] = "Sample-Alpha"
    doc_graph["study_units"][0]["samples"][0]["role"] = "实验组A"
    doc_graph["measurements"].append(
        {
            "measurement_id": "m_sub",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "厚度",
            "value_text": "16",
            "value_num": 16.0,
            "unit": "μm",
            "conditions": "",
            "baseline_delta": "",
            "data_origin": "table_measured",
            "measurement_object": "substrate",
            "locator_ids": ["loc1"],
        }
    )
    doc_graph["observations"][0]["observation_object"] = "composite_separator"
    doc_graph["observations"][0]["sample_ids"] = ["s1", "s2"]
    diag_warn = schemas.diagnose_step_a_quality(doc_graph)
    assert diag_warn["blocking"] == []
    assert any(
        "substrate" in w and "s1" in w and "composite_separator" in w for w in diag_warn["warnings"]
    )

    # Once s1 also has a composite_separator measurement, the structural warning clears
    doc_graph["measurements"].append(
        {
            "measurement_id": "m_comp",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "厚度",
            "value_text": "20",
            "value_num": 20.0,
            "unit": "μm",
            "conditions": "",
            "baseline_delta": "",
            "data_origin": "table_measured",
            "measurement_object": "composite_separator",
            "locator_ids": ["loc1"],
        }
    )
    diag_clean = schemas.diagnose_step_a_quality(doc_graph)
    assert not any("substrate" in w and "s1" in w for w in diag_clean["warnings"])


def test_effective_audit_flags_skips_p2_minor_and_skips_fast_repair(tmp_path: Path):
    audit_raw = {
        "flagged_items": [
            {"item_id": "m1", "issue": "轻微措辞差异", "severity": "P2_minor"},
            {"item_id": "m2", "issue": "数值错误", "severity": "P0_fact_error"},
            {"item_id": "m3", "issue": "遗漏关键条件", "severity": "P1_key_omission"},
            {"item_id": "m4", "issue": "未分级旧问题"},
        ]
    }
    eff = agent._effective_audit_flags(audit_raw, material_type="paper")
    assert [x["item_id"] for x in eff] == ["m2", "m3", "m4"]

    # Fast mode must NOT trigger fast repair when only P2_minor flags exist
    stages_seen: list[str] = []

    def _p2_only_runner(prompt, schema, sandbox_setup, settings, *, stage="agent"):
        sb = tmp_path / f"p2_sb_{len(stages_seen)}"
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        stages_seen.append(stage)
        if stage == "material_extract":
            return _base_doc(), {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.98,
                "recall_rate": 0.95,
                "summary": "仅有轻微格式建议",
                "flagged_items": [
                    {"item_id": "m1", "issue": "轻微格式差异", "severity": "P2_minor"}
                ],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage {stage}")

    material = {
        "material_id": "mat-p2",
        "domain_code": "battery-separator",
        "title": "Al2O3 涂覆隔膜",
        "material_type": "paper",
        "source_pages": [{"page": 1, "text": "Al2O3 separator"}],
        "fulltext_md": "## Page 1\nAl2O3 separator\n",
    }
    domain_info = {
        "domain_code": "battery-separator",
        "name": "锂电隔膜",
        "description": "隔膜",
        "focus_hints": "离子电导率",
        "standard_metrics": "离子电导率 (mS/cm)",
        "formulation_slots": "基膜、功能填料",
    }
    _, audit_report, _ = agent.run_material_pipeline(
        material,
        domain_info,
        {"agent_profiles": {}},
        run_options={"refine_mode": "fast", "render_images": False},
        runner=_p2_only_runner,
    )
    assert stages_seen == ["material_extract", "material_audit"]
    assert not audit_report.get("fast_flag_repaired")


def test_shared_prompt_core_rules_and_noise_reduction():
    ext = agent.DEFAULT_AGENT_PROFILES["material_extract"]["default_prompt_template"]
    fb = agent.DEFAULT_AGENT_PROFILES["rd_feedback"]["default_prompt_template"]
    audit = agent.DEFAULT_AGENT_PROFILES["material_audit"]["default_prompt_template"]
    fb_audit = agent.DEFAULT_AGENT_PROFILES["rd_feedback_audit"]["default_prompt_template"]

    for tpl in (ext, fb):
        assert "evidence_profile" in tpl
        assert "3–8 条" in tpl
        assert "禁止纯数字复述" in tpl
        assert "仅填本条结论独有差异" in tpl

    for tpl in (audit, fb_audit):
        assert "P0_fact_error" in tpl
        assert "P1_key_omission" in tpl
        assert "P2_minor" in tpl


def test_run_material_pipeline_semantic_gate_and_fast_missed_repair(tmp_path: Path):
    bad_draft = _base_doc()
    bad_draft["measurements"][0]["unit"] = "mS"  # blocking dimensional contradiction
    repaired_draft = _base_doc()

    stages_seen: list[str] = []
    prompts_seen: list[str] = []
    sandbox_files_seen: list[set[str]] = []

    def _runner(prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"):
        sb = tmp_path / f"sb_{len(stages_seen)}"
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        stages_seen.append(stage)
        prompts_seen.append(prompt)
        source_dir = sb / "source"
        sandbox_files_seen.append({p.name for p in source_dir.iterdir()})

        if stage == "material_extract" and len(stages_seen) == 1:
            return copy.deepcopy(bad_draft), {"stage": stage}
        if stage == "material_closure_repair":
            return copy.deepcopy(repaired_draft), {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.96,
                "recall_rate": 0.85,
                "summary": "漏抽关键曲线终点",
                "flagged_items": [],
                "missed_candidates": [
                    {
                        "description": "Fig.4 循环终点容量保留率",
                        "page": 5,
                        "quote": "Fig. 4 shows 91% retention",
                        "severity": "P1_key_omission",
                    },
                    {
                        "description": "次要排版细节",
                        "page": 2,
                        "quote": "footnote",
                        "severity": "P2_minor",
                    },
                ],
            }, {"stage": stage}
        # Fast-mode incremental patch repair call
        assert schema == schemas.FAST_REPAIR_PATCH_SCHEMA
        assert settings["agent_profiles"]["material_extract"]["effort"] == "low"
        return {
            "upsert_locators": [
                {
                    "locator_id": "L_fig4",
                    "page": 5,
                    "section": "Fig. 4",
                    "quote": "Fig. 4 shows 91% retention",
                    "evidence_role": "supports",
                }
            ],
            "sample_updates": [],
            "upsert_measurements": [
                {
                    "measurement_id": "M_fig4",
                    "unit_id": repaired_draft["study_units"][0]["unit_id"],
                    "sample_id": repaired_draft["study_units"][0]["samples"][0]["sample_id"],
                    "metric": "循环容量保持率",
                    "value_text": "91",
                    "unit": "%",
                    "conditions": "100 cycles（图表读数估算，约值）",
                    "baseline_delta": "",
                    "data_origin": "plot_estimated",
                    "locator_ids": ["L_fig4"],
                }
            ],
            "remove_measurement_ids": [],
            "upsert_observations": [],
            "remove_observation_ids": [],
            "upsert_findings": [],
            "remove_finding_ids": [],
        }, {"stage": stage}

    material = {
        "material_id": "mat-step1",
        "domain_code": "battery-separator",
        "title": "Al2O3 涂覆隔膜",
        "material_type": "paper",
        "source_pages": [{"page": 1, "text": "Al2O3 separator"}],
        "fulltext_md": "## Page 1\nAl2O3 separator\n",
    }
    domain_info = {
        "domain_code": "battery-separator",
        "name": "锂电隔膜",
        "description": "隔膜",
        "focus_hints": "离子电导率",
        "standard_metrics": "离子电导率 (mS/cm)",
        "formulation_slots": "基膜、功能填料",
    }
    draft, audit_report, _ = agent.run_material_pipeline(
        material,
        domain_info,
        {"agent_profiles": {}},
        run_options={"refine_mode": "fast", "render_images": False},
        runner=_runner,
    )

    # Semantic gate triggered material_closure_repair once
    assert stages_seen == [
        "material_extract",
        "material_closure_repair",
        "material_audit",
        "material_extract",
    ]
    assert "量纲矛盾" in prompts_seen[1]
    assert "invalid_draft.json" in sandbox_files_seen[1]

    # Fast mode repair wrote both flagged_items.json and missed_candidates.json
    assert "flagged_items.json" in sandbox_files_seen[3]
    assert "missed_candidates.json" in sandbox_files_seen[3]
    assert "missed_candidates" in prompts_seen[3]
    assert audit_report["fast_flag_repaired"] is True
    assert draft["measurements"][0]["unit"] == "mS/cm"
    assert any(
        m["metric"] == "循环容量保持率" and m["value_text"] == "91" for m in draft["measurements"]
    )
    assert audit_report["step_a_diagnostics"]["blocking"] == []
    assert "stats" in audit_report["step_a_diagnostics"]

    # P2_minor alone is filtered by _effective_audit_missed and does NOT trigger fast repair
    assert (
        agent._effective_audit_missed(
            {
                "missed_candidates": [
                    {"description": "小细节", "page": 1, "quote": "x", "severity": "P2_minor"}
                ]
            },
            material_type="paper",
        )
        == []
    )


def test_run_rd_plan_pipeline_observations_and_extended_tsv_cards(tmp_path: Path):
    doc = _base_doc()
    captured: dict = {}

    def _plan_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        sb = tmp_path / "rd_plan_sb"
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        captured["prompt"] = prompt
        captured["catalog"] = (sb / "source" / "00_catalog.md").read_text(encoding="utf-8")
        captured["meas_tsv"] = (sb / "source" / "measurements.tsv").read_text(encoding="utf-8")
        captured["obs_tsv"] = (sb / "source" / "observations.tsv").read_text(encoding="utf-8")
        captured["find_tsv"] = (sb / "source" / "findings.tsv").read_text(encoding="utf-8")
        captured["card"] = json.loads(
            (sb / "source" / "materials" / "mat-1.json").read_text(encoding="utf-8")
        )
        return {
            "generated_title": "陶瓷涂覆隔膜离子电导率优化",
            "hypothesis": "优化 Al2O3 涂覆厚度",
            "evidence_citations": [{"material_id": "mat-1", "item_id": "m1", "relevance": "基线"}],
            "experimental_matrix": [
                {
                    "sample_name": "E1",
                    "role": "实验组",
                    "formulation_or_process": "PE + 4 μm Al2O3",
                    "expected_effect": "保持高电导率",
                }
            ],
            "test_protocol": "25°C EIS",
            "success_criteria": [
                {"metric": "离子电导率", "target": ">= 1.2", "unit": "mS/cm", "method": "EIS"}
            ],
            "risk_boundaries": "注意涂布厚度均匀性",
        }, {"stage": stage}

    agent.run_rd_plan_pipeline(
        {"task_id": "MB-RD-1001", "domain_code": "battery-separator", "goal_input": "提升电导率"},
        {
            "domain_code": "battery-separator",
            "name": "锂电隔膜",
            "description": "隔膜",
            "focus_hints": "离子电导率",
            "standard_metrics": "离子电导率 (mS/cm)",
            "formulation_slots": "基膜、功能填料",
        },
        [
            {
                "material_id": "mat-1",
                "title": "Al2O3 涂覆研究",
                "material_type": "paper",
                "three_layer_draft": doc,
            }
        ],
        {"agent_profiles": {}},
        runner=_plan_runner,
    )

    card = captured["card"]
    assert card["study_units"][0]["confounders"] == "涂层厚度存在 ±0.5 μm 波动"
    assert card["study_units"][0]["missing_params"] == ["涂布固含量"]
    assert card["study_units"][0]["evidence_profile"]["control_adequacy"] == "complete"
    assert card["findings"][0]["claim_type"] == "experimental_finding"
    assert card["findings"][0]["applicable_scope"] == "25°C 液态电解液体系"
    assert card["findings"][0]["confounder_note"] == "高载量下可能增加界面阻抗"

    meas_header = captured["meas_tsv"].splitlines()[0].split("\t")
    for col in (
        "measurement_object",
        "measurement_basis",
        "test_system_id",
        "is_approx",
        "uncertainty",
        "replicates",
    ):
        assert col in meas_header

    find_header = captured["find_tsv"].splitlines()[0].split("\t")
    for col in ("claim_type", "applicable_scope", "confounder_note"):
        assert col in find_header

    obs_lines = captured["obs_tsv"].splitlines()
    assert obs_lines[0] == (
        "material_id\tdomain_code\tobservation_id\tmethod\tobservation_object\tsamples\tsummary\tconditions"
    )
    assert any(
        "mat-1\tbattery-separator\to1\tSEM\tcoating_layer\tPE-Al2O3" in ln for ln in obs_lines
    )
    assert "observations.tsv" in captured["catalog"]
    assert "observations.tsv" in captured["prompt"]
