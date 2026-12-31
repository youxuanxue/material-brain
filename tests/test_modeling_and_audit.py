"""Tests for deterministic backend quantitative modeling, RAS audit, rd_plan injection, and CLI."""

from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from material_brain import __main__ as cli_main
from material_brain import agent, db, modeling


def _make_synthetic_materials(
    *,
    n_papers: int = 6,
    samples_per_paper: int = 4,
    metric: str = "离子电导率",
    unit: str = "mS/cm",
    mode: str = "signal_higher",
    seed: int = 42,
    use_three_layer_key: bool = False,
    include_predicted: bool = False,
    include_mixed_unit: bool = False,
) -> list[dict]:
    """Build multi-paper synthetic materials using the standard 3-layer contract."""
    rng = np.random.default_rng(seed)
    materials: list[dict] = []
    for p in range(n_papers):
        mid = f"MAT-{p + 1:03d}"
        samples = []
        measurements = []
        for s in range(samples_per_paper):
            sid = f"S{s + 1}"
            ceramic_wt = float(2.0 + s * 4.5 + rng.normal(0.0, 0.3))
            dry_temp = float(60.0 + p * 8.0 + s * 5.0)
            if mode == "signal_higher":
                y_val = 0.5 + 0.18 * ceramic_wt + 0.005 * dry_temp + float(rng.normal(0.0, 0.05))
            elif mode == "signal_lower":
                y_val = max(
                    0.5, 22.0 - 1.1 * ceramic_wt - 0.02 * dry_temp + float(rng.normal(0.0, 0.2))
                )
            else:
                y_val = float(rng.normal(5.0, 2.0))

            samples.append(
                {
                    "sample_id": sid,
                    "name": f"P{p + 1}-Al2O3-{s + 1}",
                    "role": "modified" if s > 0 else "baseline",
                    "process_route": "湿法涂覆" if p % 2 == 0 else "干法涂覆",
                    "material_family": "聚烯烃陶瓷复合隔膜",
                    "modification_tags": ["Al2O3涂层"] if s > 0 else [],
                    "composition": f"PE基膜 + {ceramic_wt:.1f} wt% Al2O3",
                    "ingredients": [
                        {
                            "name": "Al2O3",
                            "role": "功能填料",
                            "amount_text": f"{ceramic_wt:.2f}",
                            "unit": "wt%",
                        },
                        {
                            "name": "PVDF",
                            "role": "粘结剂",
                            "amount_text": "3.0",
                            "unit": "wt%",
                        },
                    ],
                    "process_params": [
                        {
                            "stage": "烘干",
                            "param": "烘干温度",
                            "value_text": f"{dry_temp:.1f}",
                            "unit": "°C",
                        }
                    ],
                }
            )
            measurements.append(
                {
                    "measurement_id": f"M{s + 1:02d}",
                    "unit_id": "U1",
                    "sample_id": sid,
                    "metric": metric,
                    "value_text": f"{y_val:.3f}",
                    "value_num": round(y_val, 4),
                    "unit": unit,
                    "conditions": "25°C",
                    "data_origin": "table_measured",
                    "measurement_object": "composite_separator",
                    "measurement_basis": "整体隔膜",
                    "locator_ids": ["L1"],
                }
            )
            if include_predicted and s == 0:
                measurements.append(
                    {
                        "measurement_id": f"MP{s + 1:02d}",
                        "unit_id": "U1",
                        "sample_id": sid,
                        "metric": metric,
                        "value_text": "999.0",
                        "value_num": 999.0,
                        "unit": unit,
                        "conditions": "模型预测外推",
                        "data_origin": "model_predicted",
                        "measurement_object": "composite_separator",
                        "measurement_basis": "整体隔膜",
                        "locator_ids": ["L1"],
                    }
                )
        if include_mixed_unit and p == 0:
            measurements.append(
                {
                    "measurement_id": "MX01",
                    "unit_id": "U1",
                    "sample_id": "S1",
                    "metric": metric,
                    "value_text": "99.0",
                    "value_num": 99.0,
                    "unit": "Ω",
                    "conditions": "25°C",
                    "data_origin": "table_measured",
                    "locator_ids": ["L1"],
                }
            )

        draft = {
            "abstract_zh": f"论文 {mid} 研究氧化铝涂层对隔膜性能的影响。",
            "study_units": [
                {
                    "unit_id": "U1",
                    "question": "氧化铝用量对隔膜性能的影响",
                    "design": "梯度对比",
                    "summary": "氧化铝含量提升改善性能",
                    "limit_text": "仅限聚烯烃基膜",
                    "confounders": "涂层厚度随固含量略有变化",
                    "samples": samples,
                }
            ],
            "measurements": measurements,
            "observations": [],
            "findings": [],
            "locators": [{"locator_id": "L1", "page": 1, "section": "Results", "quote": "data"}],
        }
        mat_row = {
            "material_id": mid,
            "title": f"Separator Paper {p + 1}",
            "material_type": "paper",
            "domain_code": "separator-coating",
            "domain_name": "电池隔膜",
        }
        if use_three_layer_key:
            mat_row["three_layer"] = draft
        else:
            mat_row["three_layer_draft"] = draft
        materials.append(mat_row)
    return materials


def test_diagnose_ml_readiness_and_exclude_model_predicted():
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=3,
        metric="离子电导率 (mS/cm)",
        unit="",
        mode="signal_higher",
        use_three_layer_key=True,
        include_predicted=True,
        include_mixed_unit=True,
    )
    ds = modeling.extract_domain_modeling_dataset(mats, domain_code="separator-coating")
    assert ds["n_materials"] == 6
    assert ds["n_samples"] == 18
    assert ds["excluded_model_predicted_count"] == 6
    m_info = ds["metrics"]["离子电导率"]
    # Compatible conductivity units (mS/cm, S/cm, S/m) scale to canonical S/cm while incompatible Ω is isolated
    assert m_info["dominant_unit"] == "S/cm"
    assert m_info["n_samples"] == 18
    assert "Ω" in m_info["unit_counts"]
    assert all(rec["y"] < 0.05 for rec in m_info["records"])

    diag = modeling.diagnose_domain_ml_readiness(mats, domain_code="separator-coating")
    assert diag["n_materials"] == 6
    assert diag["n_samples"] == 18
    assert diag["excluded_model_predicted_count"] == 6
    assert diag["ingredients_coverage_rate"] == 1.0
    assert diag["process_params_coverage_rate"] == 1.0
    assert diag["confounders_coverage_rate"] == 1.0
    assert "离子电导率" in diag["modelable_metrics"]
    m_row = diag["metrics"][0]
    assert m_row["metric"] == "离子电导率"
    assert m_row["modelable"] is True
    assert m_row["explicit_value_num_rate"] == 1.0
    assert m_row["parseable_numeric_rate"] == 1.0
    assert m_row["measurement_object_rate"] > 0.9


def test_real_signal_passes_group_kfold_and_ras_permutation_audit():
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=123,
    )
    ds = modeling.extract_domain_modeling_dataset(mats, domain_code="separator-coating")
    res = modeling.fit_and_audit_metric(ds, "离子电导率")
    assert res["status"] == "passed"
    assert res["procedure_audit_passed"] is True
    assert res["predictions_withheld"] is False
    assert res["n_splits"] == 5
    assert res["oof_spearman"] >= 0.8
    assert res["oof_ndcg10"] >= 0.85
    assert res["perm_mean_spearman"] < 0.25
    assert len(res["feature_drivers"]) >= 1
    assert any("Al2O3" in d["feature"] for d in res["feature_drivers"])
    assert len(res["exploration_hints"]) == 3

    md = modeling.render_model_insights_markdown(
        mats, domain_code="separator-coating", domain_name="电池隔膜"
    )
    assert len(md.splitlines()) <= 80
    assert "通过 RAS 审计" in md
    assert "关键驱动因素" in md
    assert "高潜力/高不确定性探索区" in md


def test_random_noise_fails_ras_audit_and_withholds_predictions():
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="noise",
        seed=7,
    )
    ds = modeling.extract_domain_modeling_dataset(mats, domain_code="separator-coating")
    res = modeling.fit_and_audit_metric(ds, "离子电导率")
    assert res["procedure_audit_passed"] is False
    assert res["predictions_withheld"] is True
    assert res["feature_drivers"] == []
    assert res["exploration_hints"] == []
    assert not np.isnan(res["oof_spearman"])
    assert not np.isnan(res["perm_mean_spearman"])

    md = modeling.render_model_insights_markdown(
        mats, domain_code="separator-coating", domain_name="电池隔膜"
    )
    assert len(md.splitlines()) <= 80
    assert "扣留预测" in md
    assert "关键驱动因素" not in md


def test_lower_is_better_thermal_shrinkage_ndcg_direction():
    y_true = np.array(
        [1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0, 15.0, 20.0, 25.0, 30.0, 40.0], dtype=np.float64
    )
    ndcg_perfect = modeling._compute_ndcg_at_k(y_true, y_true, direction="lower_is_better", k=10)
    ndcg_inverted = modeling._compute_ndcg_at_k(y_true, -y_true, direction="lower_is_better", k=10)
    assert ndcg_perfect == 1.0
    assert ndcg_inverted < 0.55

    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="热收缩率",
        unit="%",
        mode="signal_lower",
        seed=99,
    )
    ds = modeling.extract_domain_modeling_dataset(mats, domain_code="separator-coating")
    res = modeling.fit_and_audit_metric(ds, "热收缩率")
    assert res["direction"] == "lower_is_better"
    assert res["procedure_audit_passed"] is True
    assert res["oof_ndcg10"] >= 0.85


def test_rd_plan_injects_model_insights_and_preserves_readonly_sandbox():
    assert agent.ALLOWED_SANDBOX_TOOLS == ("Read", "Grep", "Glob")
    assert (
        "source/model_insights.md"
        in agent.DEFAULT_AGENT_PROFILES["rd_plan"]["default_prompt_template"]
    )

    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=42,
    )
    captured_files: dict[str, str] = {}

    def fake_runner(prompt, schema, setup_fn, settings, stage=""):
        assert stage == "rd_plan"
        with tempfile.TemporaryDirectory() as tmpdir:
            wdir = Path(tmpdir)
            setup_fn(wdir)
            insights_path = wdir / "source" / "model_insights.md"
            assert insights_path.is_file()
            captured_files["insights"] = insights_path.read_text(encoding="utf-8")
        return (
            {
                "generated_title": "高电导率氧化铝复合隔膜配方优化",
                "hypothesis": "适度提升 Al2O3 负载量并控制烘干温度可提高离子电导率。",
                "experimental_matrix": [
                    {
                        "sample_name": "Control-PE",
                        "role": "baseline",
                        "formulation_and_process": "PE基膜 + 0 wt% Al2O3",
                        "rationale": "对照组",
                    }
                ],
                "test_protocol": "25°C EIS 测离子电导率",
                "success_criteria": ["离子电导率 >= 2.0 mS/cm"],
                "risk_boundaries": ["高填充量可能增大涂层脱落风险"],
                "evidence_citations": [
                    {"material_id": "MAT-001", "item_id": "M01", "note": "参考基线"}
                ],
            },
            {"stage": stage, "ok": True},
        )

    task = {
        "task_id": "MB-RD-0001",
        "domain_code": "separator-coating",
        "goal_input": "提升聚烯烃陶瓷复合隔膜离子电导率至 2.0 mS/cm 以上",
    }
    domain_info = {
        "domain_code": "separator-coating",
        "name": "电池隔膜",
        "description": "锂电池隔膜与涂层",
        "focus_hints": "离子电导率、热收缩率",
        "standard_metrics": "离子电导率 (mS/cm), 热收缩率 (%)",
        "formulation_slots": "基膜、填料、粘结剂",
        "domain_rules": "",
    }
    settings = {"agent_profiles": {}}

    plan, _ = agent.run_rd_plan_pipeline(task, domain_info, mats, settings, runner=fake_runner)
    assert plan["generated_title"]
    assert "定量建模与 RAS 审计摘要" in captured_files["insights"]
    assert "通过 RAS 审计" in captured_files["insights"]
    assert len(captured_files["insights"].splitlines()) <= 80

    # Empty materials must degrade gracefully without blocking rd_plan
    captured_files.clear()
    plan_empty, _ = agent.run_rd_plan_pipeline(task, domain_info, [], settings, runner=fake_runner)
    assert plan_empty["generated_title"]
    assert "存量可建模性诊断" in captured_files["insights"]
    assert "暂无可用于定量建模的指标数据" in captured_files["insights"]


def test_model_audit_cli(monkeypatch, capsys):
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=42,
    )

    @contextmanager
    def fake_connect():
        yield object()

    monkeypatch.setattr(db, "connect", fake_connect)
    monkeypatch.setattr(db, "list_confirmed_domain_materials", lambda conn, domain_code="": mats)

    cli_main.main(
        [
            "model-audit",
            "--domain",
            "separator-coating",
            "--metric",
            "离子电导率",
            "--json",
        ]
    )
    out_json = capsys.readouterr().out
    payload = json.loads(out_json)
    assert payload["domain_code"] == "separator-coating"
    assert payload["readiness"]["n_materials"] == 6
    assert len(payload["audits"]) == 1
    assert payload["audits"][0]["procedure_audit_passed"] is True

    cli_main.main(["model-audit", "--domain", "separator-coating"])
    out_text = capsys.readouterr().out
    assert "model-audit(separator-coating)" in out_text
    assert "PASS" in out_text


def test_sparse_numeric_feature_survives_bootstrap_and_group_kfold():
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=123,
    )
    # Add a sparse numeric ingredient present in only 2 samples of paper 1
    p1_samples = mats[0]["three_layer_draft"]["study_units"][0]["samples"]
    p1_samples[0]["ingredients"].append(
        {"name": "SiO2", "role": "功能填料", "amount_text": "1.5", "unit": "wt%"}
    )
    p1_samples[1]["ingredients"].append(
        {"name": "SiO2", "role": "功能填料", "amount_text": "3.0", "unit": "wt%"}
    )

    ds = modeling.extract_domain_modeling_dataset(mats, domain_code="separator-coating")
    res = modeling.fit_and_audit_metric(ds, "离子电导率")
    assert res["procedure_audit_passed"] is True
    assert res["n_features"] >= 1
    assert len(res["feature_drivers"]) >= 1

    md = modeling.render_model_insights_markdown(
        mats, domain_code="separator-coating", domain_name="电池隔膜"
    )
    assert "通过 RAS 审计" in md
    assert len(md.splitlines()) <= 80

    # Also verify min_papers=1 is safely guarded to >= 2 for GroupKFold
    tiny_ds = modeling.extract_domain_modeling_dataset(mats[:1], domain_code="separator-coating")
    tiny_res = modeling.fit_and_audit_metric(tiny_ds, "离子电导率", min_samples=1, min_papers=1)
    assert tiny_res["status"] == "insufficient_data"
    assert tiny_res["procedure_audit_passed"] is False


def test_compatible_units_unify_and_incompatible_feature_units_isolate():
    # Half papers report ionic conductivity in mS/cm, half in S/cm -> must unify into S/cm without dropping papers
    mats_ms = _make_synthetic_materials(
        n_papers=3,
        samples_per_paper=3,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=11,
    )
    mats_s = _make_synthetic_materials(
        n_papers=3,
        samples_per_paper=3,
        metric="离子电导率",
        unit="S/cm",
        mode="signal_higher",
        seed=12,
    )
    for idx, m in enumerate(mats_s):
        m["material_id"] = f"MAT-S-{idx + 1:03d}"
        for meas in m["three_layer_draft"]["measurements"]:
            meas["value_num"] = round(float(meas["value_num"]) * 1e-3, 6)
            meas["value_text"] = str(meas["value_num"])
        # Mix incompatible ingredient unit (phr vs wt%) and compatible time unit (h vs min)
        for s in m["three_layer_draft"]["study_units"][0]["samples"]:
            s["ingredients"][0]["unit"] = "phr"
            s["process_params"].append(
                {"stage": "烘干", "param": "烘干时间", "value_text": "12", "unit": "h"}
            )
    for m in mats_ms:
        for s in m["three_layer_draft"]["study_units"][0]["samples"]:
            s["process_params"].append(
                {"stage": "烘干", "param": "烘干时间", "value_text": "30", "unit": "min"}
            )

    combined = mats_ms + mats_s
    ds = modeling.extract_domain_modeling_dataset(combined, domain_code="separator-coating")
    m_info = ds["metrics"]["离子电导率"]
    assert m_info["dominant_unit"] == "S/cm"
    assert m_info["n_papers"] == 6
    assert m_info["n_samples"] == 18

    sample_ms = ds["samples"][("MAT-001", "S1")]["features"]
    sample_s = ds["samples"][("MAT-S-001", "S1")]["features"]
    # Incompatible ingredient units stay separate
    assert "ing_amt::Al2O3 [wt%]" in sample_ms and "ing_amt::Al2O3 [phr]" not in sample_ms
    assert "ing_amt::Al2O3 [phr]" in sample_s and "ing_amt::Al2O3 [wt%]" not in sample_s
    # Compatible process time units unify into seconds
    assert sample_ms["proc::烘干::烘干时间 [s]"] == 1800.0
    assert sample_s["proc::烘干::烘干时间 [s]"] == 43200.0


def test_markdown_footer_preserved_under_80_line_cap():
    mats = _make_synthetic_materials(
        n_papers=6,
        samples_per_paper=4,
        metric="离子电导率",
        unit="mS/cm",
        mode="signal_higher",
        seed=42,
    )
    # Add 30 extra metrics to force > 80 raw lines before capping
    for m in mats:
        base_meas = list(m["three_layer_draft"]["measurements"])
        for k in range(30):
            for bm in base_meas:
                extra = dict(bm)
                extra["measurement_id"] = f"{bm['measurement_id']}_E{k}"
                extra["metric"] = f"扩展指标_{k:02d}"
                m["three_layer_draft"]["measurements"].append(extra)

    md = modeling.render_model_insights_markdown(
        mats, domain_code="separator-coating", domain_name="电池隔膜", max_metrics=30
    )
    lines = md.splitlines()
    assert len(lines) <= 80
    assert "## 3. 使用边界提示" in lines
    assert "严禁直接替代机理判断与实验验证" in lines[-1]
