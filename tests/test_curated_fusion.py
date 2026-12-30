"""Tests for material_brain.curated_fusion and refusion CLI subcommands."""

from __future__ import annotations

import io
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from material_brain import __main__ as cli_main
from material_brain import curated_fusion


def _build_test_xlsx(
    path: Path,
    rows: list[list[tuple[str, str, int | None]]],
    *,
    custom_num_fmts: dict[int, str] | None = None,
    cell_xfs: list[int] | None = None,
) -> Path:
    """Create a minimal valid XLSX file using stdlib zipfile + xml.etree.

    Each cell is (value, cell_type, style_idx) where cell_type is 's' (shared string),
    'n' (number), or 'inlineStr'.
    """
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def _intern(text: str) -> int:
        if text not in ss_index:
            ss_index[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_index[text]

    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ET.register_namespace("", ns)

    ws = ET.Element(f"{{{ns}}}worksheet")
    sheet_data = ET.SubElement(ws, f"{{{ns}}}sheetData")

    for r_idx, row in enumerate(rows, start=1):
        row_el = ET.SubElement(sheet_data, f"{{{ns}}}row", {"r": str(r_idx)})
        for c_idx, (val, ctype, s_idx) in enumerate(row):
            col_letter = ""
            n = c_idx + 1
            while n > 0:
                n, rem = divmod(n - 1, 26)
                col_letter = chr(ord("A") + rem) + col_letter
            attrs: dict[str, str] = {"r": f"{col_letter}{r_idx}"}
            if s_idx is not None:
                attrs["s"] = str(s_idx)
            if ctype == "s":
                attrs["t"] = "s"
                c_el = ET.SubElement(row_el, f"{{{ns}}}c", attrs)
                v_el = ET.SubElement(c_el, f"{{{ns}}}v")
                v_el.text = str(_intern(val))
            elif ctype == "inlineStr":
                attrs["t"] = "inlineStr"
                c_el = ET.SubElement(row_el, f"{{{ns}}}c", attrs)
                is_el = ET.SubElement(c_el, f"{{{ns}}}is")
                t_el = ET.SubElement(is_el, f"{{{ns}}}t")
                t_el.text = val
            else:
                c_el = ET.SubElement(row_el, f"{{{ns}}}c", attrs)
                v_el = ET.SubElement(c_el, f"{{{ns}}}v")
                v_el.text = val

    sst = ET.Element(
        f"{{{ns}}}sst", {"count": str(len(shared_strings)), "uniqueCount": str(len(shared_strings))}
    )
    for text in shared_strings:
        si = ET.SubElement(sst, f"{{{ns}}}si")
        t_el = ET.SubElement(si, f"{{{ns}}}t")
        t_el.text = text

    style_sheet = ET.Element(f"{{{ns}}}styleSheet")
    if custom_num_fmts:
        num_fmts = ET.SubElement(
            style_sheet, f"{{{ns}}}numFmts", {"count": str(len(custom_num_fmts))}
        )
        for fid, code in custom_num_fmts.items():
            ET.SubElement(num_fmts, f"{{{ns}}}numFmt", {"numFmtId": str(fid), "formatCode": code})
    xfs = cell_xfs or [0]
    cell_xfs_el = ET.SubElement(style_sheet, f"{{{ns}}}cellXfs", {"count": str(len(xfs))})
    for fid in xfs:
        ET.SubElement(cell_xfs_el, f"{{{ns}}}xf", {"numFmtId": str(fid)})

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/worksheets/sheet1.xml", ET.tostring(ws, encoding="utf-8", xml_declaration=True)
        )
        zf.writestr(
            "xl/sharedStrings.xml", ET.tostring(sst, encoding="utf-8", xml_declaration=True)
        )
        zf.writestr(
            "xl/styles.xml", ET.tostring(style_sheet, encoding="utf-8", xml_declaration=True)
        )
    path.write_bytes(buf.getvalue())
    return path


def _row_s(values: list[str]) -> list[tuple[str, str, int | None]]:
    return [(v, "s", None) for v in values]


HEADERS = [
    "File Name",
    "DOI",
    "Literature Title",
    "Publication Year",
    "Material Type (Bare Separator)",
    "Thermal Treatment Temperature",
    "Thermal Shrinkage",
    "Unit",
    "Modification Type",
    "Modification Component",
    "Filler",
    "Solid-to-Liquid Ratio",
    "Porosity (Modified Separator)",
    "Unit",
    "Thickness (Modified Separator)",
    "Unit",
    "Ionic Conductivity",
    "Unit",
    "Thermal Shrinkage",
    "Unit",
    "Thermal Treatment Temperature",
]


def test_load_workbook_drag_fill_and_ambiguity_warnings(tmp_path: Path) -> None:
    xlsx = tmp_path / "curated.xlsx"
    # Style 0 = General, Style 1 = Excel date format numFmtId=14
    rows = [
        _row_s(HEADERS),
        # 106.pdf: 2-row HFP content = 6mol% -> 7mol%, Al2O4 -> Al2O5, mS cm-2 -> mS cm-3, porosity & shrinkage ambiguity
        [
            ("106.pdf", "s", 0),
            ("10.1000/106", "s", 0),
            ("Paper 106", "s", 0),
            ("2024", "s", 0),
            ("PP", "s", 0),
            ("120", "n", 0),
            ("20", "n", 0),
            ("%", "s", 0),
            ("Coating", "s", 0),
            ("HFP content = 6mol%", "s", 0),
            ("Al2O4", "s", 0),
            ("45321", "n", 1),  # Excel serial date style
            ("65", "n", 0),
            ("%", "s", 0),
            ("22", "n", 0),
            ("um", "s", 0),
            ("1.5", "n", 0),
            ("mS cm-2", "s", 0),
            ("3", "n", 0),
            ("%", "s", 0),
            ("150, 180", "s", 0),
        ],
        [
            ("106.pdf", "s", 0),
            ("10.1000/106", "s", 0),
            ("Paper 106", "s", 0),
            ("2024", "s", 0),
            ("PP", "s", 0),
            ("121", "n", 0),  # only 2-row temp +1 -> must NOT trigger drag-fill
            ("5 (MD)", "s", 0),  # has MD -> must NOT trigger shrinkage ambiguity
            ("%", "s", 0),
            ("Coating", "s", 0),
            ("HFP content = 7mol%", "s", 0),
            ("Al2O5", "s", 0),
            ("1:2", "s", 0),
            ("", "s", 0),
            ("%", "s", 0),
            ("", "s", 0),
            ("um", "s", 0),
            ("1.8", "n", 0),
            ("mS cm-3", "s", 0),
            ("4 (TD)", "s", 0),
            ("%", "s", 0),
            ("150", "s", 0),
        ],
        # 200.pdf: H3O -> H4O -> H5O, E17MMS -> E18MMS, plus legitimate particle size gradient (no false positive)
        _row_s(
            [
                "200.pdf",
                "10.1000/200",
                "Paper 200",
                "2023",
                "PE",
                "130",
                "10 (area)",
                "%",
                "Blend",
                "H3O",
                "E17MMS",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.2",
                "mS/cm",
                "2 (MD)",
                "%",
                "130",
            ]
        ),
        _row_s(
            [
                "200.pdf",
                "10.1000/200",
                "Paper 200",
                "2023",
                "PE",
                "130",
                "12 (area)",
                "%",
                "Blend",
                "H4O",
                "E18MMS",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.3",
                "mS/cm",
                "2 (MD)",
                "%",
                "130",
            ]
        ),
        _row_s(
            [
                "200.pdf",
                "10.1000/200",
                "Paper 200",
                "2023",
                "PE",
                "130",
                "14 (area)",
                "%",
                "Blend",
                "H5O",
                "SiO2 (10 nm)",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.4",
                "mS/cm",
                "2 (MD)",
                "%",
                "130",
            ]
        ),
        _row_s(
            [
                "200.pdf",
                "10.1000/200",
                "Paper 200",
                "2023",
                "PE",
                "130",
                "15 (area)",
                "%",
                "Blend",
                "PVDF",
                "SiO2 (11 nm)",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.5",
                "mS/cm",
                "2 (MD)",
                "%",
                "130",
            ]
        ),
    ]
    _build_test_xlsx(xlsx, rows, cell_xfs=[0, 14])

    bundles = curated_fusion.load_curated_workbook(xlsx)
    assert [b.file_name for b in bundles] == ["106.pdf", "200.pdf"]

    b106, b200 = bundles
    drag_msgs_106 = [
        w["message"] for w in b106.cleaning_warnings if w["kind"] == "drag_fill_suspect"
    ]
    assert any("HFP content = 6mol% -> HFP content = 7mol%" in m for m in drag_msgs_106)
    assert any("Al2O4 -> Al2O5" in m for m in drag_msgs_106)
    assert any("mS cm-2 -> mS cm-3" in m for m in drag_msgs_106)
    # 2-row temp 120 -> 121 must NOT be flagged
    assert not any("120 -> 121" in m for m in drag_msgs_106)

    # Excel serial date and array mismatch
    assert any(w["kind"] == "excel_serial_format" for w in b106.cleaning_warnings)
    assert any(w["kind"] == "array_length_mismatch" for w in b106.cleaning_warnings)

    # Object ambiguity warnings
    amb_106 = [w for w in b106.cleaning_warnings if w["kind"] == "object_ambiguity"]
    amb_cols = {w["column"] for w in amb_106}
    assert "Porosity (Modified Separator)" in amb_cols
    assert "Thickness (Modified Separator)" in amb_cols
    assert "Bare Thermal Shrinkage" in amb_cols
    assert "Modified Thermal Shrinkage" in amb_cols
    assert all(
        "measurement_object" in w["message"] and "measurement_basis" in w["message"]
        for w in amb_106
    )

    # 200.pdf: H3O/H4O/H5O & E17MMS/E18MMS flagged, but SiO2 (10 nm) -> SiO2 (11 nm) NOT flagged
    drag_msgs_200 = [
        w["message"] for w in b200.cleaning_warnings if w["kind"] == "drag_fill_suspect"
    ]
    assert any("H3O -> H4O -> H5O" in m for m in drag_msgs_200)
    assert any("E17MMS -> E18MMS" in m for m in drag_msgs_200)
    assert not any("10 nm" in m for m in drag_msgs_200)
    # 200.pdf has MD/area on all shrinkage values and empty modified porosity/thickness -> 0 object_ambiguity
    assert not any(w["kind"] == "object_ambiguity" for w in b200.cleaning_warnings)

    # 7-key reference_payload
    ref = curated_fusion.build_reference_payload(b106, main_page_count=8)
    assert set(ref.keys()) == {
        "fusion_mode",
        "curated_meta",
        "curated_rows",
        "cleaning_warnings",
        "si_file_name",
        "main_page_count",
        "si_pages",
    }
    assert ref["fusion_mode"] == "dual_fusion"
    assert ref["main_page_count"] == 8
    assert ref["si_file_name"] is None
    assert ref["si_pages"] == []


class _FakeCursor:
    def __init__(self, rows=None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, materials: dict[str, dict], domain_info: dict, settings: dict) -> None:
        self.materials = materials
        self.domain_info = domain_info
        self.settings = settings
        self.commits = 0
        self.last_update_params: tuple | None = None

    def execute(self, sql: str, params=()):
        s = " ".join(sql.split()).lower()
        if "from materials m" in s and "select distinct" in s:
            domain_code = params[0]
            rows = [
                dict(m)
                for m in self.materials.values()
                if m["status"] != "deleted"
                and (
                    m["domain_code"] == domain_code or domain_code in (m.get("domain_codes") or [])
                )
            ]
            return _FakeCursor(rows)
        if "from materials" in s and "where material_id = %s" in s and "select" in s:
            mid = params[0]
            m = self.materials.get(mid)
            if m and m["status"] != "deleted":
                return _FakeCursor([dict(m)])
            return _FakeCursor([])
        if s.startswith("update materials set"):
            self.last_update_params = params
            title, parsed_md, origin_kind, ref_j, draft_j, audit_j, mid, sha = params
            m = self.materials.get(mid)
            if not m or m["file_sha256"] != sha:
                return _FakeCursor(rowcount=0)
            if title:
                m["title"] = title
            if parsed_md:
                m["parsed_markdown"] = parsed_md
            if origin_kind:
                m["origin_kind"] = origin_kind
            m["reference_payload"] = ref_j.obj if hasattr(ref_j, "obj") else ref_j
            m["three_layer_draft"] = draft_j.obj if hasattr(draft_j, "obj") else draft_j
            m["audit_report"] = audit_j.obj if hasattr(audit_j, "obj") else audit_j
            m["revision"] += 1
            return _FakeCursor(rowcount=1)
        raise AssertionError(f"Unexpected SQL in test: {sql}")

    def commit(self) -> None:
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _sample_draft(measurement_count: int = 3, extra_text: str = "") -> dict:
    return {
        "title": "Sample Paper",
        "abstract_zh": "摘要",
        "source_meta": {
            "original_title": "Sample Paper",
            "doi": "10.1000/x",
            "year": "2024",
            "venue": "J",
        },
        "study_units": [
            {
                "unit_id": "unit-1",
                "ordinal": 1,
                "question": "q",
                "design": "d",
                "summary": "s",
                "limit_text": "",
                "samples": [
                    {
                        "sample_id": "s-1",
                        "name": extra_text or "PP-PVDF",
                        "role": "实验组",
                        "composition": "PP + PVDF",
                        "process_route": "表面涂覆",
                        "material_family": "聚合物功能复合",
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": f"m-{i + 1}",
                "unit_id": "unit-1",
                "sample_id": "s-1",
                "metric": "离子电导率",
                "value_text": "1.5",
                "unit": "mS/cm",
                "conditions": "",
                "baseline_delta": "",
                "locator_ids": ["loc-1"],
            }
            for i in range(measurement_count)
        ],
        "findings": [],
        "locators": [
            {
                "locator_id": "loc-1",
                "page": 1,
                "section": "Results",
                "quote": "q",
                "evidence_role": "supports",
            }
        ],
    }


def test_audit_run_and_idempotent_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xlsx = tmp_path / "audit.xlsx"
    rows = [
        _row_s(HEADERS),
        # healthy.pdf (1 row, clean)
        _row_s(
            [
                "healthy.pdf",
                "10.1000/1",
                "H",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "PVDF",
                "SiO2",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.5",
                "mS/cm",
                "2 (MD)",
                "%",
                "120",
            ]
        ),
        # residual_drag.pdf (2 rows with Al2O4 -> Al2O5)
        _row_s(
            [
                "residual_drag.pdf",
                "10.1000/2",
                "D",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "PVDF",
                "Al2O4",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.5",
                "mS/cm",
                "2 (MD)",
                "%",
                "120",
            ]
        ),
        _row_s(
            [
                "residual_drag.pdf",
                "10.1000/2",
                "D",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "PVDF",
                "Al2O5",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.6",
                "mS/cm",
                "2 (MD)",
                "%",
                "120",
            ]
        ),
        # unfused.pdf (2 rows with 6mol% -> 7mol%)
        _row_s(
            [
                "unfused.pdf",
                "10.1000/3",
                "U",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "HFP content = 6mol%",
                "",
                "1:1",
                "60",
                "%",
                "",
                "um",
                "1.1",
                "mS/cm",
                "3",
                "%",
                "120",
            ]
        ),
        _row_s(
            [
                "unfused.pdf",
                "10.1000/3",
                "U",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "HFP content = 7mol%",
                "",
                "1:1",
                "62",
                "%",
                "",
                "um",
                "1.2",
                "mS/cm",
                "3",
                "%",
                "120",
            ]
        ),
        # unmatched.pdf
        _row_s(
            [
                "unmatched.pdf",
                "10.1000/4",
                "M",
                "2024",
                "PP",
                "120",
                "10 (MD)",
                "%",
                "Coating",
                "PI",
                "",
                "1:1",
                "",
                "%",
                "",
                "um",
                "1.0",
                "mS/cm",
                "2 (MD)",
                "%",
                "120",
            ]
        ),
    ]
    _build_test_xlsx(xlsx, rows)

    created_ts = datetime(2026, 1, 1, tzinfo=UTC)
    materials = {
        "mat-healthy": {
            "material_id": "mat-healthy",
            "domain_code": "separator-coating",
            "domain_codes": ["separator-coating"],
            "title": "Healthy",
            "file_name": "healthy.pdf",
            "file_sha256": "sha-h",
            "file_bytes": b"%PDF-1.4",
            "origin_kind": "dual_fusion",
            "status": "confirmed",
            "revision": 1,
            "parsed_markdown": "## Page 1\n\nhealthy",
            "reference_payload": {"fusion_mode": "dual_fusion", "curated_rows": [{"row_index": 2}]},
            "three_layer_draft": _sample_draft(3),
            "audit_report": {"precision_rate": 1.0},
            "created_at": created_ts,
            "updated_at": created_ts,
        },
        "mat-drag": {
            "material_id": "mat-drag",
            "domain_code": "separator-coating",
            "domain_codes": ["separator-coating"],
            "title": "Drag",
            "file_name": "residual_drag.pdf",
            "file_sha256": "sha-d",
            "file_bytes": b"%PDF-1.4",
            "origin_kind": "dual_fusion",
            "status": "confirmed",
            "revision": 1,
            "parsed_markdown": "## Page 1\n\ndrag",
            "reference_payload": {
                "fusion_mode": "dual_fusion",
                "curated_rows": [{"row_index": 3}, {"row_index": 4}],
            },
            "three_layer_draft": _sample_draft(1, extra_text="PP + Al2O5"),
            "audit_report": {"precision_rate": 0.9},
            "created_at": created_ts,
            "updated_at": created_ts,
        },
        "mat-unfused": {
            "material_id": "mat-unfused",
            "domain_code": "separator-coating",
            "domain_codes": ["separator-coating"],
            "title": "Unfused",
            "file_name": "unfused.pdf",
            "file_sha256": "sha-u",
            "file_bytes": b"%PDF-1.4-unfused",
            "origin_kind": "upload",
            "status": "confirmed",
            "revision": 1,
            "parsed_markdown": "## Page 1\n\nunfused\n\n## Page 2\n\npage2",
            "reference_payload": None,
            "three_layer_draft": _sample_draft(1),
            "audit_report": None,
            "created_at": created_ts,
            "updated_at": created_ts,
        },
    }
    domain_info = {
        "domain_code": "separator-coating",
        "name": "锂电隔膜涂覆",
        "description": "separator",
        "focus_hints": "",
        "standard_metrics": "",
        "formulation_slots": "",
        "authority_ref": "",
    }
    settings = {"profiles": {}}
    conn = _FakeConn(materials, domain_info, settings)

    monkeypatch.setattr(curated_fusion.db, "get_domain", lambda c, dc: domain_info)
    monkeypatch.setattr(
        curated_fusion.db, "load_model_settings", lambda c, include_secret=False: settings
    )
    monkeypatch.setattr(
        curated_fusion.db, "get_material", lambda c, mid, include_bytes=False: dict(materials[mid])
    )

    report = curated_fusion.audit_fusion_coverage(conn, xlsx, domain_code="separator-coating")
    assert report["healthy_fused_count"] == 1
    assert [m["material_id"] for m in report["unfused_materials"]] == ["mat-unfused"]
    assert [m["material_id"] for m in report["fused_with_warnings"]] == ["mat-drag"]
    assert any("residual_drag_fill:Al2O5" in r for r in report["fused_with_warnings"][0]["reasons"])
    assert any("low_measurement_count" in r for r in report["fused_with_warnings"][0]["reasons"])
    assert [m["file_name"] for m in report["unmatched_in_excel"]] == ["unmatched.pdf"]

    # Dry run
    dry = curated_fusion.run_refusion_batch(lambda: conn, xlsx, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["target_count"] == 1
    assert dry["targets"][0]["material_id"] == "mat-unfused"

    # Stub run_material_pipeline to avoid external LLM calls and verify curated_reference injection
    captured_materials: list[dict] = []

    def _stub_pipeline(mat, dom, st, **kwargs):
        captured_materials.append(mat)
        return (
            _sample_draft(4, extra_text="PP + PVDF-HFP (6mol%)"),
            {"schema_valid": True, "precision_rate": 0.98},
            [],
        )

    monkeypatch.setattr(curated_fusion.agent, "run_material_pipeline", _stub_pipeline)

    bundle_path = tmp_path / "refusion_bundle.json"
    res = curated_fusion.run_refusion_batch(
        lambda: conn,
        xlsx,
        only_unfused=True,
        refine_mode="fast",
        concurrency=2,
        export_bundle=bundle_path,
        runner=lambda *a, **kw: ({}, {}),
    )
    assert res["succeeded"] == 1
    assert res["failed"] == 0
    assert res["results"][0]["metrics_before"]["measurements"] == 1
    assert res["results"][0]["metrics_after"]["measurements"] == 4
    for key in (
        "observations_count",
        "evidence_quality_ratio",
        "speculation_overrated_count",
        "vendor_spec_or_text_reported_count",
        "ingredient_properties_count",
        "approx_or_numeric_count",
    ):
        assert key in res["results"][0]["metrics_before"]
        assert key in res["results"][0]["metrics_after"]
    assert len(captured_materials) == 1
    assert captured_materials[0]["reference_payload"]["fusion_mode"] == "dual_fusion"
    assert captured_materials[0]["reference_payload"]["main_page_count"] == 2
    assert captured_materials[0]["file_bytes"] == b"%PDF-1.4-unfused"
    assert captured_materials[0]["status"] == "confirmed"
    assert materials["mat-unfused"]["revision"] == 1  # not mutated until apply
    assert materials["mat-unfused"]["origin_kind"] == "upload"

    # Apply bundle (first time -> applied, revision 1 -> 2, status stays confirmed, origin_kind -> dual_fusion)
    apply_1 = curated_fusion.apply_refusion_bundle(conn, bundle_path)
    assert apply_1["applied"] == 1
    assert apply_1["skipped_idempotent"] == 0
    assert materials["mat-unfused"]["revision"] == 2
    assert materials["mat-unfused"]["status"] == "confirmed"
    assert materials["mat-unfused"]["origin_kind"] == "dual_fusion"
    assert materials["mat-unfused"]["reference_payload"]["fusion_mode"] == "dual_fusion"

    # Apply bundle second time -> idempotent, revision remains 2
    apply_2 = curated_fusion.apply_refusion_bundle(conn, bundle_path)
    assert apply_2["applied"] == 0
    assert apply_2["skipped_idempotent"] == 1
    assert materials["mat-unfused"]["revision"] == 2

    # SHA mismatch protection
    bad_bundle = tmp_path / "bad_bundle.json"
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    payload["items"][0]["file_sha256"] = "wrong-sha"
    bad_bundle.write_text(json.dumps(payload), encoding="utf-8")
    apply_bad = curated_fusion.apply_refusion_bundle(conn, bad_bundle)
    assert apply_bad["skipped_sha_mismatch"] == 1
    assert materials["mat-unfused"]["revision"] == 2


def test_cli_refusion_subcommands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    xlsx = tmp_path / "cli.xlsx"
    _build_test_xlsx(
        xlsx,
        [
            _row_s(HEADERS),
            _row_s(
                [
                    "a.pdf",
                    "10.1/a",
                    "A",
                    "2024",
                    "PP",
                    "120",
                    "5 (MD)",
                    "%",
                    "Coating",
                    "PVDF",
                    "",
                    "1:1",
                    "",
                    "%",
                    "",
                    "um",
                    "1.0",
                    "mS/cm",
                    "2 (MD)",
                    "%",
                    "120",
                ]
            ),
        ],
    )
    bundle_file = tmp_path / "b.json"
    bundle_file.write_text(json.dumps({"items": []}), encoding="utf-8")

    @contextmanager
    def _fake_connect():
        yield _FakeConn({}, {}, {})

    monkeypatch.setattr(cli_main.db, "connect", _fake_connect)
    monkeypatch.setattr(cli_main.db, "get_domain", lambda c, dc: {"domain_code": dc})
    monkeypatch.setattr(cli_main.db, "load_model_settings", lambda c, include_secret=False: {})

    monkeypatch.setattr(sys, "argv", ["mb", "refusion-audit", "--excel", str(xlsx), "--json"])
    cli_main.main()
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["excel_papers"] == 1

    monkeypatch.setattr(sys, "argv", ["mb", "refusion-run", "--excel", str(xlsx), "--dry-run"])
    cli_main.main()
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["dry_run"] is True

    monkeypatch.setattr(sys, "argv", ["mb", "refusion-apply", "--bundle", str(bundle_file)])
    cli_main.main()
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["total"] == 0


def test_refusion_quality_metrics_and_origin_kind_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xlsx = tmp_path / "quality.xlsx"
    _build_test_xlsx(
        xlsx,
        [
            _row_s(HEADERS),
            _row_s(
                [
                    "q.pdf",
                    "10.1/q",
                    "Q",
                    "2024",
                    "PP",
                    "120",
                    "5 (MD)",
                    "%",
                    "Coating",
                    "PVDF",
                    "",
                    "1:1",
                    "",
                    "%",
                    "",
                    "um",
                    "1.0",
                    "mS/cm",
                    "2 (MD)",
                    "%",
                    "120",
                ]
            ),
        ],
    )

    from material_brain import schemas

    rich_draft = _sample_draft(2)
    rich_draft["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "PVDF",
            "role": "粘结剂",
            "properties": [
                {"prop": "Mw", "value_text": "500k", "unit": ""},
                {"prop": "D50", "value_text": "20", "unit": "nm", "value_num": 20.0},
            ],
        }
    ]
    rich_draft["measurements"][0]["data_origin"] = "vendor_spec"
    rich_draft["measurements"][0]["value_num"] = 1.5
    rich_draft["measurements"][1]["data_origin"] = "text_reported"
    rich_draft["measurements"][1]["is_approx"] = True
    rich_draft["observations"] = [
        {
            "observation_id": "o-1",
            "unit_id": "unit-1",
            "sample_ids": ["s-1"],
            "method": "SEM",
            "summary": "Uniform porous coating layer",
            "locator_ids": ["loc-1"],
        },
        {
            "observation_id": "o-2",
            "unit_id": "unit-1",
            "sample_ids": ["s-1"],
            "method": "FTIR",
            "summary": "Characteristic C-F peak observed",
            "locator_ids": ["loc-1"],
        },
    ]
    rich_draft["findings"] = [
        {
            "finding_id": "f-1",
            "unit_id": "unit-1",
            "relation_to_l1": "supports",
            "statement": "Coating improves ionic conductivity",
            "claim_type": "experimental_finding",
            "evidence_basis": "experimental",
            "assessment": "supported",
            "evidence_quality": {
                "evidence_type": "direct_experimental",
                "control_adequacy": "adequate",
                "repeatability": "n=3",
                "variable_control": "controlled",
                "consistency": "consistent",
                "applicability": "high",
            },
            "measurement_ids": ["m-1"],
            "locator_ids": ["loc-1"],
        },
        {
            "finding_id": "f-2",
            "unit_id": "unit-1",
            "relation_to_l1": "supports",
            "statement": "Authors speculate pore tortuosity decreases",
            "claim_type": "author_speculation",
            "evidence_basis": "mechanistic_prior",
            "assessment": "supported",
            "measurement_ids": [],
            "locator_ids": ["loc-1"],
        },
    ]
    assert schemas.validate_three_layer(rich_draft) == []

    materials = {
        "mat-q": {
            "material_id": "mat-q",
            "domain_code": "separator-coating",
            "domain_codes": ["separator-coating"],
            "title": "Q",
            "file_name": "q.pdf",
            "file_sha256": "sha-q",
            "file_bytes": b"%PDF-1.4-q",
            "origin_kind": "upload",
            "status": "confirmed",
            "revision": 1,
            "parsed_markdown": "## Page 1\n\nq",
            "reference_payload": None,
            "three_layer_draft": _sample_draft(1),
            "audit_report": None,
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
    }
    conn = _FakeConn(materials, {"domain_code": "separator-coating"}, {})
    monkeypatch.setattr(curated_fusion.db, "get_domain", lambda c, dc: {"domain_code": dc})
    monkeypatch.setattr(
        curated_fusion.db, "load_model_settings", lambda c, include_secret=False: {}
    )
    monkeypatch.setattr(
        curated_fusion.db, "get_material", lambda c, mid, include_bytes=False: dict(materials[mid])
    )
    monkeypatch.setattr(
        curated_fusion.agent,
        "run_material_pipeline",
        lambda mat, dom, st, **kw: (rich_draft, {"schema_valid": True}, []),
    )

    bundle_path = tmp_path / "q_bundle.json"
    res = curated_fusion.run_refusion_batch(
        lambda: conn,
        xlsx,
        export_bundle=bundle_path,
        runner=lambda *a, **kw: ({}, {}),
    )
    after = res["results"][0]["metrics_after"]
    assert after["observations_count"] == 2
    assert after["evidence_quality_ratio"] == 0.5
    assert after["speculation_overrated_count"] == 1
    assert after["vendor_spec_or_text_reported_count"] == 2
    assert after["ingredient_properties_count"] == 2
    assert after["approx_or_numeric_count"] == 2

    # Verify apply_refusion_bundle updates origin_kind='dual_fusion' even when item omits origin_kind
    # and even if reference_payload/three_layer_draft already match in DB while origin_kind was 'upload'
    payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    payload["items"][0].pop("origin_kind", None)
    materials["mat-q"]["reference_payload"] = payload["items"][0]["reference_payload"]
    materials["mat-q"]["three_layer_draft"] = payload["items"][0]["three_layer_draft"]
    materials["mat-q"]["origin_kind"] = "upload"
    bundle_no_ok = tmp_path / "q_bundle_no_ok.json"
    bundle_no_ok.write_text(json.dumps(payload), encoding="utf-8")

    apply_res = curated_fusion.apply_refusion_bundle(conn, bundle_no_ok)
    assert apply_res["applied"] == 1
    assert materials["mat-q"]["origin_kind"] == "dual_fusion"


def test_apply_item_to_db_preserves_sql_null_for_none_reference_payload() -> None:
    materials = {
        "mat-upload": {
            "material_id": "mat-upload",
            "domain_code": "separator-coating",
            "domain_codes": ["separator-coating"],
            "title": "Upload Paper",
            "file_name": "upload.pdf",
            "file_sha256": "sha-upload",
            "file_bytes": b"%PDF-1.4-upload",
            "origin_kind": "upload",
            "status": "confirmed",
            "revision": 2,
            "parsed_markdown": "## Page 1\n\nupload",
            "reference_payload": None,
            "three_layer_draft": _sample_draft(1),
            "audit_report": None,
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
    }
    conn = _FakeConn(materials, {"domain_code": "separator-coating"}, {})
    item = {
        "material_id": "mat-upload",
        "file_sha256": "sha-upload",
        "origin_kind": "upload",
        "reference_payload": None,
        "three_layer_draft": _sample_draft(2),
        "audit_report": {"schema_valid": True},
    }

    status = curated_fusion._apply_item_to_db(conn, item)
    assert status == "applied"
    assert conn.last_update_params is not None
    assert conn.last_update_params[3] is None
    assert materials["mat-upload"]["reference_payload"] is None
    assert materials["mat-upload"]["origin_kind"] == "upload"
