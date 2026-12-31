"""Step 1 tests for Science Library projection, ML pure-numeric export, and web routes."""

from __future__ import annotations

import csv
import io
import zipfile
from types import SimpleNamespace

import pytest

from material_brain import db, export, schemas, web


class _FakeResult:
    def __init__(self, row: dict | None = None, rows: list[dict] | None = None):
        self._row = row
        self._rows = rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Minimal in-memory connection stub for unit-testing db/web without PostgreSQL."""

    def __init__(self, *, material: dict | None = None):
        self.info = SimpleNamespace(host="stub", port=5432, dbname="step1_test")
        self.material = material
        self.updated_drafts: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass

    def execute(self, sql: str, params=()):
        s = " ".join(sql.split())
        if "SELECT signing_key FROM instance_config" in s:
            return _FakeResult(row={"signing_key": "test-signing-key"})
        if "SELECT (SELECT COUNT(*) FROM materials" in s:
            return _FakeResult(
                row={
                    "cnt": 1,
                    "max_u": "2026-12-31T00:00:00",
                    "sum_rev": 1,
                    "doms": "separator-coating:电池隔膜",
                    "md_cnt": 1,
                    "md_max_at": "2026-12-31T00:00:00",
                    "md_sig": "sig1",
                }
            )
        if "SELECT material_id, three_layer_draft FROM materials" in s:
            if self.material:
                return _FakeResult(
                    rows=[
                        {
                            "material_id": self.material["material_id"],
                            "three_layer_draft": self.material["three_layer_draft"],
                        }
                    ]
                )
            return _FakeResult(rows=[])
        if "UPDATE materials SET title =" in s:
            # params: (new_title, Jsonb(edited), Jsonb(audit), material_id)
            if len(params) >= 2 and hasattr(params[1], "obj"):
                self.updated_drafts.append(params[1].obj)
            return _FakeResult()
        return _FakeResult(rows=[])


def _rich_three_layer_doc() -> dict:
    return {
        "title": "Step 1 科学库与 ML 导出测试论文",
        "abstract_zh": "测试摘要",
        "source_meta": {
            "original_title": "Test Paper",
            "doi": "10.1000/step1",
            "year": "2026",
            "venue": "J. Test",
        },
        "test_systems": [
            {
                "system_id": "ts_1",
                "name": "LCO/Li扣式半电池",
                "system_type": "coin_half_cell",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "question": "Al2O3 涂覆对隔膜性能的影响",
                "design": "对比未涂覆与涂覆隔膜",
                "summary": "涂覆提升热稳定性与离子电导率",
                "limit_text": "仅测试 25°C 与 150°C",
                "confounders": "涂覆厚度与孔隙率同步变化",
                "missing_params": ["浆料固含量", "涂布速度"],
                "evidence_profile": {
                    "control_adequacy": "complete",
                    "repeatability": "replicated_with_error",
                    "variable_control": "multi_variable_coupled",
                },
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-Al2O3-1",
                        "role": "experimental",
                        "process_route": "湿法涂覆",
                        "material_family": "PE/Al2O3",
                        "composition": "PE + Al2O3",
                    },
                    {
                        "sample_id": "s2",
                        "name": "PE-Bare",
                        "role": "control",
                        "process_route": "湿法",
                        "material_family": "PE",
                        "composition": "PE",
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "M1",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "ionic_conductivity",
                "value_text": "1.2",
                "value_num": 1.2,
                "unit": "mS/cm",
                "conditions": "25°C",
                "baseline_delta": "+0.4 mS/cm",
                "data_origin": "measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "EIS 阻抗谱",
                "metric_direction": "higher_better",
                "is_approx": False,
                "uncertainty": "±0.05",
                "replicates": "n=3",
                "test_system_id": "ts_1",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "M2",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "thermal_shrinkage",
                "value_text": "80-90",
                "unit": "%",
                "conditions": "150°C",
                "baseline_delta": "",
                "data_origin": "plot_estimated",
                "measurement_object": "base_substrate",
                "measurement_basis": "MD 1h",
                "metric_direction": "lower_better",
                "is_approx": True,
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "M3",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "ionic_conductivity",
                "value_text": "0.8",
                "value_num": 0.8,
                "unit": "mS/cm",
                "conditions": "25°C",
                "baseline_delta": "",
                "data_origin": "measured",
                "measurement_object": "composite_separator",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "M4",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "ionic_conductivity",
                "value_text": "0.9",
                "value_num": 0.9,
                "unit": "mS/cm",
                "conditions": "30°C",
                "baseline_delta": "",
                "data_origin": "text_reported",
                "measurement_object": "composite_separator",
                "locator_ids": ["L1"],
            },
        ],
        "observations": [
            {
                "observation_id": "O1",
                "unit_id": "u1",
                "sample_ids": ["s1", "s2"],
                "method": "SEM",
                "observation_object": "coating_layer",
                "summary": "纳米氧化铝颗粒均匀覆盖基膜孔隙",
                "conditions": "表面形貌 5 kV",
                "test_system_id": "ts_1",
                "locator_ids": ["L1"],
            },
            {
                "observation_id": "O2",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "XPS",
                "observation_object": "composite_separator",
                "summary": "Al-O 键特征峰增强",
                "conditions": "高分辨谱",
                "locator_ids": ["L2"],
            },
        ],
        "findings": [
            {
                "finding_id": "F1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "Al2O3 涂覆层提升离子电导率",
                "conditions": "25°C",
                "assessment": "well_supported",
                "assessment_rationale": "有完整对照与重复性数据",
                "evidence_basis": "experimental",
                "claim_type": "property_comparison",
                "applicable_scope": "聚烯烃基膜涂覆体系",
                "confounder_note": "孔隙率与厚度存在耦合",
                "evidence_quality": {
                    "evidence_type": "直接实测",
                    "control_adequacy": "完整对照",
                    "repeatability": "3次重复",
                    "variable_control": "多变量耦合",
                    "consistency": "一致",
                    "applicability": "适用",
                },
                "measurement_ids": ["M1", "M3"],
                "observation_ids": ["O1"],
                "locator_ids": ["L1"],
            },
            {
                "finding_id": "F2",
                "unit_id": "u1",
                "relation_to_l1": "qualifies",
                "statement": "高温下涂覆层抑制热收缩的机理源于刚性骨架支撑",
                "conditions": "150°C",
                "assessment": "plausible",
                "assessment_rationale": "基于 SEM 形貌推测",
                "evidence_basis": "mechanistic_prior",
                "claim_type": "mechanism_hypothesis",
                "measurement_ids": ["M2"],
                "observation_ids": ["O1"],
                "locator_ids": ["L2"],
            },
        ],
        "locators": [
            {
                "locator_id": "L1",
                "page": 3,
                "section": "3.1",
                "quote": "Ionic conductivity reached 1.2 mS/cm",
                "evidence_role": "primary",
            },
            {
                "locator_id": "L2",
                "page": 5,
                "section": "3.2",
                "quote": "SEM and XPS confirmed uniform Al2O3 layer",
                "evidence_role": "primary",
            },
        ],
    }


def _make_confirmed_row(doc: dict) -> dict:
    return {
        "material_id": "MAT-STEP1-001",
        "domain_code": "separator-coating",
        "domain_name": "电池隔膜",
        "domain_codes": ["separator-coating"],
        "domain_names": ["电池隔膜"],
        "material_type": "paper",
        "title": doc["title"],
        "confirmed_by": "tester",
        "confirmed_at": "2026-12-31T00:00:00",
        "three_layer_draft": doc,
        "study_units": doc["study_units"],
        "locators": doc["locators"],
        "test_systems": doc["test_systems"],
        "measurements": doc["measurements"],
        "findings": doc["findings"],
        "observations": doc["observations"],
        "measurements_count": len(doc["measurements"]),
        "findings_count": len(doc["findings"]),
        "observations_count": len(doc["observations"]),
    }


def test_project_library_views_observations_and_filters(monkeypatch):
    doc = _rich_three_layer_doc()
    row = _make_confirmed_row(doc)
    monkeypatch.setattr(
        db,
        "_confirmed_materials",
        lambda conn, domain_code="", material_type="", view="all": [row],
    )
    conn = _FakeConn(material=row)

    proj_all = db.project_library_views(conn, view="all")
    assert proj_all["total_observations"] == 2
    assert proj_all["filtered_observations"] == 2
    assert len(proj_all["observations"]) == 2

    m0 = proj_all["measurements"][0]
    for key in (
        "data_origin",
        "measurement_object",
        "measurement_basis",
        "metric_direction",
        "is_approx",
        "uncertainty",
        "replicates",
        "test_system_id",
        "test_system_name",
    ):
        assert key in m0
    assert m0["test_system_id"] == "ts_1"
    assert m0["test_system_name"] == "LCO/Li扣式半电池"
    assert m0["measurement_basis"] == "EIS 阻抗谱"
    assert m0["uncertainty"] == "±0.05"
    assert m0["replicates"] == "n=3"

    f0 = proj_all["findings"][0]
    for key in (
        "claim_type",
        "applicable_scope",
        "confounder_note",
        "evidence_quality",
        "unit_evidence_profile",
    ):
        assert key in f0
    assert f0["claim_type"] == "property_comparison"
    assert f0["applicable_scope"] == "聚烯烃基膜涂覆体系"
    assert f0["confounder_note"] == "孔隙率与厚度存在耦合"
    assert f0["evidence_quality"]["control_adequacy"] == "完整对照"
    assert f0["unit_evidence_profile"]["control_adequacy"] == "complete"

    o0 = proj_all["observations"][0]
    for key in (
        "material_id",
        "material_title",
        "material_type",
        "domain_code",
        "domain_name",
        "domain_names",
        "unit_id",
        "unit_question",
        "observation_id",
        "method",
        "observation_object",
        "sample_names",
        "summary",
        "conditions",
        "test_system_name",
        "pages",
    ):
        assert key in o0
    assert o0["sample_names"] == ["PE-Al2O3-1", "PE-Bare"]
    assert o0["test_system_name"] == "LCO/Li扣式半电池"
    assert o0["pages"] == [3]

    # Filters: data_origin, measurement_object, claim_type, observation_object
    proj_m = db.project_library_views(
        conn,
        view="measurements",
        data_origin="plot_estimated",
        measurement_object="base_substrate",
    )
    assert proj_m["filtered_measurements"] == 1
    assert proj_m["measurements"][0]["measurement_id"] == "M2"

    proj_f = db.project_library_views(conn, view="findings", claim_type="mechanism_hypothesis")
    assert proj_f["filtered_findings"] == 1
    assert proj_f["findings"][0]["finding_id"] == "F2"

    proj_o = db.project_library_views(
        conn, view="observations", observation_object="coating_layer", page=1, per_page=1
    )
    assert proj_o["total_observations"] == 2
    assert proj_o["filtered_observations"] == 1
    assert len(proj_o["observations"]) == 1
    assert proj_o["observations"][0]["observation_id"] == "O1"


def test_build_library_wide_table_readable_and_ml_modes(monkeypatch):
    doc = _rich_three_layer_doc()
    row = _make_confirmed_row(doc)
    monkeypatch.setattr(
        db,
        "_confirmed_materials",
        lambda conn, domain_code="", material_type="": [row],
    )

    headers_r, rows_r = export.build_library_wide_table(None, mode="readable")
    assert "混杂警示" not in headers_r
    assert "缺失参数" not in headers_r
    assert "离子电导率" in headers_r
    assert "热收缩率" in headers_r

    headers_ml, rows_ml = export.build_library_wide_table(None, mode="ml")
    assert "混杂警示" in headers_ml
    assert "缺失参数" in headers_ml
    assert "离子电导率（数值）" in headers_ml
    assert "离子电导率（单位）" in headers_ml
    assert "离子电导率（来源与口径）" in headers_ml
    assert "热收缩率（数值）" in headers_ml
    assert "热收缩率（单位）" in headers_ml
    assert "热收缩率（来源与口径）" in headers_ml

    rec_s1 = dict(zip(headers_ml, rows_ml[0], strict=True))
    rec_s2 = dict(zip(headers_ml, rows_ml[1], strict=True))
    assert rec_s1["混杂警示"] == "涂覆厚度与孔隙率同步变化"
    assert rec_s1["缺失参数"] == "浆料固含量；涂布速度"

    # s1 has single scalar ionic_conductivity (1.2 mS/cm), parseable by float()
    assert rec_s1["离子电导率（数值）"] != ""
    assert float(rec_s1["离子电导率（数值）"]) == pytest.approx(1.2)
    assert rec_s1["离子电导率（单位）"] == "mS/cm"
    assert "EIS 阻抗谱" in rec_s1["离子电导率（来源与口径）"]

    # s1 has range "80-90" for thermal_shrinkage -> unparseable scalar must be empty
    assert rec_s1["热收缩率（数值）"] == ""

    # s2 has two conflicting ionic_conductivity values (0.8 vs 0.9) -> must be empty
    assert rec_s2["离子电导率（数值）"] == ""

    # Every non-empty numeric cell in ML table must be directly parseable by float()
    num_cols = [h for h in headers_ml if h.endswith("（数值）")]
    for r in rows_ml:
        rmap = dict(zip(headers_ml, r, strict=True))
        for nc in num_cols:
            if rmap[nc] != "":
                float(rmap[nc])

    # CSV and XLSX rendering remain compatible
    csv_bytes = export.render_csv_bytes(headers_ml, rows_ml)
    parsed_csv = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert parsed_csv[0] == headers_ml
    assert len(parsed_csv) == 3

    xlsx_bytes = export.render_xlsx_bytes(headers_ml, rows_ml)
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert "xl/worksheets/sheet1.xml" in zf.namelist()

    with pytest.raises(ValueError):
        export.build_library_wide_table(None, mode="invalid")


def test_web_routes_library_export_context_and_edit_preserves_evidence_profile(monkeypatch):
    doc = _rich_three_layer_doc()
    row = _make_confirmed_row(doc)
    row["status"] = "confirmed"
    fake_conn = _FakeConn(material=row)

    monkeypatch.setattr(
        db,
        "_confirmed_materials",
        lambda conn, domain_code="", material_type="", view="all": [row],
    )
    monkeypatch.setattr(db, "init_schema", lambda conn: None)
    monkeypatch.setattr(db, "list_domains", lambda conn: [])
    monkeypatch.setattr(db, "get_material", lambda conn, material_id: dict(row))

    captured_ctx: list[dict] = []
    real_render = web.render_template

    def _spy_render(template, **kwargs):
        captured_ctx.append({"template": template, **kwargs})
        return f"rendered:{template}"

    monkeypatch.setattr(web, "render_template", _spy_render)

    app = web.create_app(conn_factory=lambda: fake_conn)
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["actor"] = "tester"
        sess["csrf"] = "tok-step1"

    # 1. /library?view=observations + filters + render_page global context
    res_obs = client.get(
        "/library?view=observations&observation_object=coating_layer"
        "&data_origin=measured&measurement_object=composite_separator&claim_type=property_comparison"
    )
    assert res_obs.status_code == 200
    ctx = captured_ctx[-1]
    assert ctx["view"] == "observations"
    assert ctx["observation_object_filter"] == "coating_layer"
    assert ctx["data_origin_filter"] == "measured"
    assert ctx["measurement_object_filter"] == "composite_separator"
    assert ctx["claim_type_filter"] == "property_comparison"
    assert ctx["proj"]["total_observations"] == 2
    assert ctx["proj"]["filtered_observations"] == 1
    assert ctx["evidence_profile_keys"] == (
        "control_adequacy",
        "repeatability",
        "variable_control",
    )
    assert "control_adequacy" in ctx["evidence_profile_labels"]
    assert "P0_fact_error" in ctx["audit_severity_labels"]

    # 2. /library/export?mode=ml filename suffix & invalid mode
    res_ml_csv = client.get("/library/export?format=csv&mode=ml&domain=separator-coating")
    assert res_ml_csv.status_code == 200
    assert (
        'filename="material-brain-library-separator-coating-ml.csv"'
        in res_ml_csv.headers["Content-Disposition"]
    )
    res_ml_xlsx = client.get("/library/export?format=xlsx&mode=ml")
    assert res_ml_xlsx.status_code == 200
    assert 'filename="material-brain-library-ml.xlsx"' in res_ml_xlsx.headers["Content-Disposition"]

    res_bad_mode = client.get("/library/export?format=csv&mode=bogus")
    assert res_bad_mode.status_code == 400

    # 3. source_detail structured edit preserves study_units[].evidence_profile
    # Note: schemas.py is owned by core-pipeline; stub validate_three_layer here so
    # evidence_profile is accepted before branch merge.
    monkeypatch.setattr(schemas, "validate_three_layer", lambda doc: [])
    monkeypatch.setattr(web, "render_template", real_render)
    res_edit = client.post(
        "/sources/MAT-STEP1-001/edit",
        data={
            "_csrf": "tok-step1",
            "edit_mode": "structured",
            "title": doc["title"],
            "unit_0_question": "更新后的研究问题",
        },
    )
    assert res_edit.status_code == 303
    assert len(fake_conn.updated_drafts) == 1
    saved_draft = fake_conn.updated_drafts[0]
    assert saved_draft["study_units"][0]["question"] == "更新后的研究问题"
    assert saved_draft["study_units"][0]["evidence_profile"] == {
        "control_adequacy": "complete",
        "repeatability": "replicated_with_error",
        "variable_control": "multi_variable_coupled",
    }
