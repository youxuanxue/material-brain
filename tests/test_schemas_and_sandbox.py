"""Tests for orthogonal 3-layer schemas, SSRF guard, and restricted claude CLI sandbox."""

from __future__ import annotations

import http.client
import io
import socket
import urllib.request
import zipfile
from pathlib import Path

import pytest

from material_brain import agent, db, parser, schemas


def sample_three_layer(title: str = "测试陶瓷涂覆隔膜论文") -> dict:
    return {
        "title": title,
        "abstract_zh": "研究 Al2O3 纳米涂层对 PE 隔膜 140°C 热收缩率的抑制效果。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "Al2O3 涂覆能否降低 PE 隔膜热收缩率？",
                "design": "对比未涂覆 PE 与 Al2O3 涂覆 PE。",
                "summary": "140°C 热收缩率由 45% 降至 5%。",
                "limit_text": "140°C / 30 min",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "Bare PE",
                        "role": "对照",
                        "composition": "16 um PE",
                    },
                    {
                        "sample_id": "s2",
                        "name": "PE-Al2O3",
                        "role": "实验组",
                        "composition": "PE + Al2O3",
                    },
                ],
                "figure": {"caption": "Fig.1", "locator_id": "l1"},
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "热收缩率",
                "value_text": "5",
                "unit": "%",
                "conditions": "140°C, 30 min",
                "baseline_delta": "较 Bare PE -40 pct",
                "locator_ids": ["l1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "Al2O3 涂层显著抑制 PE 隔膜高温热收缩。",
                "conditions": "140°C, 30 min",
                "assessment": "supported",
                "assessment_rationale": "原文 Table 1 实测支撑",
                "measurement_ids": ["m1"],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 2,
                "section": "3.1",
                "quote": "PE-Al2O3 exhibited 5% shrinkage at 140 °C.",
                "evidence_role": "supports",
            }
        ],
    }


def test_orthogonal_three_layer_closure_validator():
    assert schemas.validate_three_layer(sample_three_layer()) == []

    bad_unit = sample_three_layer()
    bad_unit["measurements"][0]["unit_id"] = "u999"
    assert any("u999" in e for e in schemas.validate_three_layer(bad_unit))

    bad_sample = sample_three_layer()
    bad_sample["measurements"][0]["sample_id"] = "s999"
    assert any("s999" in e for e in schemas.validate_three_layer(bad_sample))

    bad_meas = sample_three_layer()
    bad_meas["findings"][0]["measurement_ids"] = ["m999"]
    assert any("m999" in e for e in schemas.validate_three_layer(bad_meas))

    bad_loc = sample_three_layer()
    bad_loc["findings"][0]["locator_ids"] = ["l999"]
    assert any("l999" in e for e in schemas.validate_three_layer(bad_loc))

    bad_assess = sample_three_layer()
    bad_assess["findings"][0]["assessment"] = "proven"
    assert any("assessment" in e for e in schemas.validate_three_layer(bad_assess))


def test_parser_ssrf_and_readonly_sandbox(tmp_path: Path):
    for bad_url in ("http://127.0.0.1:8768/", "http://localhost/admin", "http://10.0.0.5/x"):
        with pytest.raises(parser.SourceParseError):
            parser.validate_public_url(bad_url)

    pages, full = parser.parse_source_bytes(
        "doc.html", b"<h1>Lab</h1><script>evil()</script><p>Shrinkage 5%</p>"
    )
    assert len(pages) == 1
    assert "evil()" not in full
    assert "Shrinkage 5%" in full

    sandbox = parser.build_readonly_sandbox(
        tmp_path,
        metadata={"material_id": "m1"},
        fulltext=full,
        pages=pages,
    )
    assert (sandbox / "fulltext.md").stat().st_mode & 0o777 == 0o444


def test_claude_cli_restricted_sandbox_and_env(tmp_path: Path, monkeypatch):
    assert agent.validate_agent_tools(["Read", "Grep", "Read"]) == ["Read", "Grep"]
    assert agent.validate_agent_tools([]) == []
    for forbidden in (["Bash"], ["Write"], ["Read", "Edit"]):
        with pytest.raises(ValueError):
            agent.validate_agent_tools(forbidden)

    cmd = agent.build_claude_command(
        "/usr/local/bin/claude",
        "gpt-6.3-astra",
        2.0,
        schemas.THREE_LAYER_SCHEMA,
        tools=["Read"],
        system_prompt="严禁估算未报告数值",
        effort="high",
    )
    assert "--bare" in cmd
    assert "--safe-mode" in cmd
    assert "--restricted" in cmd
    assert cmd[cmd.index("--tools") + 1] == "Read"
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert cmd[cmd.index("--append-system-prompt") + 1] == "严禁估算未报告数值"
    assert "--json-schema" in cmd

    cmd_notool = agent.build_claude_command(
        "/usr/local/bin/claude", "gpt-6.3-astra", 2.0, schemas.THREE_LAYER_SCHEMA, tools=[]
    )
    assert cmd_notool[cmd_notool.index("--tools") + 1] == ""

    monkeypatch.setenv("HOST_SECRET_XYZ", "never-leak")
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1171")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    env = agent.build_child_env("sk-key-1", "https://api.tokenkey.dev", tmp_path)
    assert "HOST_SECRET_XYZ" not in env
    assert "HTTPS_PROXY" not in env  # socks5 proxy must be stripped for claude CLI
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["ANTHROPIC_API_KEY"] == "sk-key-1"
    assert env["ANTHROPIC_BASE_URL"] == "https://api.tokenkey.dev"

    env_explicit = agent.build_child_env(
        "sk-key-1", "https://api.tokenkey.dev", tmp_path, proxy_url="http://127.0.0.1:8888"
    )
    assert env_explicit["HTTPS_PROXY"] == "http://127.0.0.1:8888"

    # Error extraction prefers stdout JSON result over noisy unrecognized_model telemetry
    detail = agent._extract_cli_failure_detail(
        b'{"is_error":true,"result":"Unable to connect to API (ConnectionRefused)"}',
        b'[claude-code:unrecognized_model] {"model":"gpt-6.3-astra"}\n',
    )
    assert "ConnectionRefused" in detail
    assert "unrecognized_model" not in detail

    assert db.mask_api_key("") == ""
    assert db.mask_api_key("1234") == "****"
    assert db.mask_api_key("sk-12345") == "sk****45"
    assert db.mask_api_key("sk-tk-abcdef9876") == "sk-t****9876"


def _make_docx(doc_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_xlsx(shared_xml: str, sheet_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_docx_xlsx_and_zip_security_guards():
    docx_bytes = _make_docx(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>隔膜热收缩实验记录</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>样品</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>收缩率</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>PI-10</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>2.4%</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    pages, full = parser.parse_source_bytes("lab.docx", docx_bytes)
    assert len(pages) == 1
    assert "隔膜热收缩实验记录" in full
    assert "| PI-10 | 2.4% |" in full

    xlsx_bytes = _make_xlsx(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>配方</t></si><si><t>热收缩率(%)</t></si><si><t>Al2O3-PVDF</t></si>"
        "</sst>",
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>3.1</v></c></row>'
        "</sheetData></worksheet>",
    )
    x_pages, x_full = parser.parse_source_bytes("data.xlsx", xlsx_bytes)
    assert len(x_pages) == 1
    assert "| 配方 | 热收缩率(%) |" in x_full
    assert "| Al2O3-PVDF | 3.1 |" in x_full

    # Negative: corrupted archive, XXE/entity declaration, and zip bomb size limit
    with pytest.raises(parser.SourceParseError):
        parser.parse_source_bytes("bad.docx", b"not-a-zip")

    xxe_docx = _make_docx(
        '<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>'
    )
    with pytest.raises(parser.SourceParseError, match="XML 实体"):
        parser.parse_source_bytes("xxe.docx", xxe_docx)

    padded_xxe_docx = _make_docx(
        f"<!-- {'A' * 6000} -->"
        '<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>'
    )
    with pytest.raises(parser.SourceParseError, match="XML 实体"):
        parser.parse_source_bytes("padded-xxe.docx", padded_xxe_docx)

    multi_buf = io.BytesIO()
    with zipfile.ZipFile(multi_buf, "w") as zf:
        for n in ("1", "2", "10"):
            zf.writestr(
                f"xl/worksheets/sheet{n}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData><row r="1"><c r="A1"><v>{n}</v></c></row></sheetData>'
                "</worksheet>",
            )
    multi_pages, _ = parser.parse_source_bytes("multi.xlsx", multi_buf.getvalue())
    assert [p.splitlines()[0] for p in multi_pages] == [
        "## Page 1 (sheet1)",
        "## Page 2 (sheet2)",
        "## Page 3 (sheet10)",
    ]

    big_buf = io.BytesIO()
    with zipfile.ZipFile(big_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "<w:document/>")
        zf.writestr("blob.txt", b"A" * (21 * 1024 * 1024))
    with pytest.raises(parser.SourceParseError, match="上限"):
        parser.parse_source_bytes("bomb.docx", big_buf.getvalue())


def test_fetch_url_blocks_redirect_to_private_ip(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "public.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    class _RedirectResp:
        def __init__(self, url: str, target: str):
            self.url = url
            self.code = 302
            self.msg = "Found"
            self.headers = http.client.HTTPMessage()
            self.headers["Location"] = target

        def geturl(self):
            return self.url

        def info(self):
            return self.headers

        def read(self, _n=-1):
            return b""

        def close(self):
            pass

    def fake_https_open(self, req):
        return _RedirectResp(req.full_url, "http://127.0.0.1:8768/settings")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)

    with pytest.raises(parser.SourceParseError, match="内网或保留地址"):
        parser.fetch_url_source("https://public.example/paper.html")


def test_humanize_helpers_translate_machine_tokens():
    assert schemas.humanize_metric("storage_modulus") == "储能模量"
    assert schemas.humanize_metric("热收缩率") == "热收缩率"
    assert schemas.humanize_role("control") == "对照组"
    assert schemas.humanize_role("treatment") == "实验组"
    assert (
        schemas.humanize_conditions("temperature=100, temperature_unit=degC, duration=1 d")
        == "100 °C · 1 d"
    )
    assert (
        schemas.humanize_conditions("solvent=toluene, temperature=30, temperature_unit=degC")
        == "30 °C · 甲苯"
    )
    assert (
        schemas.humanize_conditions(
            "charge_rate=0.5C, discharge_rate=0.5C, cycle_number=200, voltage_range=[3.0, 4.2]"
        )
        == "0.5C 充放 · 200 次循环 · 3.0–4.2 V"
    )
    assert schemas.humanize_conditions("150°C 保温 30 min") == "150°C 保温 30 min"


def test_neutralize_pdf_outline_pagemode_preserves_byte_length():
    raw = b"%PDF-1.4\n1 0 obj\n<< /PageMode /UseOutlines /Names 2 0 R >>\nendobj\n"
    cleaned = parser.neutralize_pdf_outline_pagemode(raw)
    assert len(cleaned) == len(raw)
    assert b"/UseOutlines" not in cleaned
    assert b"/PageMode /UseNone" in cleaned


def test_validate_three_layer_rejects_invalid_source_meta():
    valid_doc = {
        "title": "测试文献",
        "abstract_zh": "摘要",
        "source_meta": {
            "original_title": "Original",
            "doi": "10.1000/test",
            "year": "2024",
            "venue": "JPS",
        },
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "q",
                "design": "d",
                "summary": "s",
                "limit_text": "",
                "samples": [],
            }
        ],
        "measurements": [],
        "findings": [],
        "locators": [
            {
                "locator_id": "l1",
                "page": 1,
                "section": "sec",
                "quote": "quote",
                "evidence_role": "supports",
            }
        ],
    }
    assert schemas.validate_three_layer(valid_doc) == []

    bad_type = {**valid_doc, "source_meta": "not-a-dict"}
    assert any("source_meta 必须是对象" in e for e in schemas.validate_three_layer(bad_type))

    bad_field = {
        **valid_doc,
        "source_meta": {"original_title": "T", "doi": 123, "year": "2024", "venue": "JPS"},
    }
    assert any("source_meta.doi" in e for e in schemas.validate_three_layer(bad_field))

    bad_key = {**valid_doc, "source_meta": {"extra": "x"}}
    assert any("未知字段" in e for e in schemas.validate_three_layer(bad_key))


def test_export_normalize_numeric_and_render_csv_xlsx():
    from material_brain import export

    val, unit = export.normalize_numeric_value("7.2×10^-4", "S cm^-1")
    assert abs(val - 7.2e-4) < 1e-12
    assert unit == "S/cm"

    val2, unit2 = export.normalize_numeric_value("2-4", "um")
    assert val2 is None
    assert unit2 == "μm"

    csv_bytes = export.render_csv_bytes(["样品", "备注"], [["ACS-1", "=SUM(A1:A2)"]])
    csv_text = csv_bytes.decode("utf-8-sig")
    assert "ACS-1" in csv_text
    assert "'=SUM(A1:A2)" in csv_text

    xlsx_bytes = export.render_xlsx_bytes(["样品", "热收缩率"], [["ACS-1", "6.1 %\x00\x0b\x1f"]])
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert "xl/worksheets/sheet1.xml" in zf.namelist()
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "ACS-1" in sheet_xml
        assert "6.1 %" in sheet_xml
        assert "\x00" not in sheet_xml
        assert "\x0b" not in sheet_xml
        assert "\x1f" not in sheet_xml
        import xml.etree.ElementTree as ET

        ET.fromstring(sheet_xml)


def test_validate_three_layer_sample_process_route_and_material_family():
    doc = sample_three_layer()
    doc["study_units"][0]["samples"][0]["process_route"] = "基膜对照"
    doc["study_units"][0]["samples"][0]["material_family"] = "聚乙烯 (PE)"
    doc["study_units"][0]["samples"][1]["process_route"] = "表面涂覆"
    doc["study_units"][0]["samples"][1]["material_family"] = "PE / Al2O3 陶瓷涂覆"
    assert schemas.validate_three_layer(doc) == []

    bad_route = sample_three_layer()
    bad_route["study_units"][0]["samples"][0]["process_route"] = 123
    assert any("process_route" in e for e in schemas.validate_three_layer(bad_route))

    bad_family = sample_three_layer()
    bad_family["study_units"][0]["samples"][0]["material_family"] = 123
    assert any("material_family" in e for e in schemas.validate_three_layer(bad_family))


def test_expanded_humanize_metric_and_normalize_unit():
    from material_brain import export

    assert schemas.humanize_metric("porosity") == "孔隙率"
    assert schemas.humanize_metric("puncture_strength") == "穿刺强度"
    assert schemas.humanize_metric("coulombic_efficiency") == "库仑效率"

    assert export.normalize_unit("mg cm⁻²") == "mg/cm²"
    assert export.normalize_unit("kgf cm-2") == "kgf/cm²"
    assert export.normalize_unit("s/100ml") == "s/100 mL"
    assert export.normalize_unit("S m^-1") == "S/m"


def _build_synthetic_xlsx(headers: list[str], rows: list[list[tuple[str, str, str]]]) -> bytes:
    """Build a minimal valid XLSX with inlineStr / numeric cells and style numFmtId=20."""
    from xml.sax.saxutils import escape

    def _col_letter(idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    row_xml_parts: list[str] = []
    header_cells = "".join(
        f'<c r="{_col_letter(c)}1" t="inlineStr"><is><t>{escape(h)}</t></is></c>'
        for c, h in enumerate(headers)
    )
    row_xml_parts.append(f'<row r="1">{header_cells}</row>')

    for r_idx, row in enumerate(rows, start=2):
        cells: list[str] = []
        for c_idx, (val, c_type, style_idx) in enumerate(row):
            if val == "":
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            s_attr = f' s="{style_idx}"' if style_idx else ""
            if c_type == "inlineStr":
                cells.append(
                    f'<c r="{ref}"{s_attr} t="inlineStr"><is><t>{escape(val)}</t></is></c>'
                )
            else:
                cells.append(f'<c r="{ref}"{s_attr} t="n"><v>{escape(val)}</v></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(row_xml_parts)}</sheetData>"
        "</worksheet>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<cellXfs count="2">'
        '<xf numFmtId="0"/>'
        '<xf numFmtId="20"/>'
        "</cellXfs>"
        "</styleSheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_dual_import_load_curated_workbook_dirty_detectors(tmp_path: Path):
    from material_brain import dual_import

    headers = [
        "File_name",
        "DOI",
        "Title",
        "Year",
        "Journal",
        "Material Type (Bare Separator)",
        "Modification Type",
        "Modification Component",
        "Solid-to-Liquid Ratio",
        "Modified Thermal Treatment Temperature",
        "Modified Thermal Shrinkage",
    ]
    rows = [
        [
            ("141.pdf", "inlineStr", ""),
            ("10.1000/141", "inlineStr", ""),
            ("Test Separator Paper", "inlineStr", ""),
            ("2024", "inlineStr", ""),
            ("JPS", "inlineStr", ""),
            ("PP", "inlineStr", ""),
            ("Coating", "inlineStr", ""),
            ("Al2O3", "inlineStr", ""),
            ("0.0479166667", "n", "1"),
            ("120, 140, 160", "inlineStr", ""),
            ("1.2, 3.4", "inlineStr", ""),
        ],
        [
            ("141.pdf", "inlineStr", ""),
            ("10.1000/141", "inlineStr", ""),
            ("Test Separator Paper", "inlineStr", ""),
            ("2024", "inlineStr", ""),
            ("JPS", "inlineStr", ""),
            ("PP", "inlineStr", ""),
            ("Coating", "inlineStr", ""),
            ("Al2O4", "inlineStr", ""),
            ("", "inlineStr", ""),
            ("120", "inlineStr", ""),
            ("1.5", "inlineStr", ""),
        ],
        [
            ("141.pdf", "inlineStr", ""),
            ("10.1000/141", "inlineStr", ""),
            ("Test Separator Paper", "inlineStr", ""),
            ("2024", "inlineStr", ""),
            ("JPS", "inlineStr", ""),
            ("PP", "inlineStr", ""),
            ("Coating", "inlineStr", ""),
            ("Al2O5", "inlineStr", ""),
            ("", "inlineStr", ""),
            ("120", "inlineStr", ""),
            ("1.6", "inlineStr", ""),
        ],
    ]
    xlsx_path = tmp_path / "dirty_curated.xlsx"
    xlsx_path.write_bytes(_build_synthetic_xlsx(headers, rows))

    bundles = dual_import.load_curated_workbook(xlsx_path)
    assert len(bundles) == 1
    bundle = bundles[0]
    assert bundle.file_name == "141.pdf"
    assert len(bundle.rows) == 3

    kinds = {w["kind"] for w in bundle.cleaning_warnings}
    assert "drag_fill_suspect" in kinds
    assert "excel_serial_format" in kinds
    assert "array_length_mismatch" in kinds

    drag_w = next(w for w in bundle.cleaning_warnings if w["kind"] == "drag_fill_suspect")
    assert "Al2O3" in drag_w["message"] and "Al2O5" in drag_w["message"]

    serial_w = next(w for w in bundle.cleaning_warnings if w["kind"] == "excel_serial_format")
    assert serial_w["column"] == "Solid-to-Liquid Ratio"
    assert "0.0479166667" in serial_w["message"]

    arr_w = next(w for w in bundle.cleaning_warnings if w["kind"] == "array_length_mismatch")
    assert "3 项" in arr_w["message"] and "2 项" in arr_w["message"]


def test_agent_needs_auto_refine_gate_behavior():
    # 1. High score without hard fact errors (even with minor suggestions or source_meta.file_name noise) -> fast pass
    high_clean = {
        "precision_rate": 0.96,
        "recall_rate": 0.94,
        "flagged_items": [
            {"issue": "source_meta 缺少 file_name 字段", "severity": "minor"},
            {"issue": "建议补充实验背景描述", "severity": "minor"},
        ],
        "missed_candidates": [],
    }
    assert agent._needs_auto_refine(high_clean, round_no=1) is False

    # 2. High score WITH hard numerical/page error -> round 1 triggers refine, round 2 stops
    high_hard_mag = {
        "precision_rate": 0.95,
        "recall_rate": 0.91,
        "flagged_items": [{"issue": "离子电导率数量级错误", "severity": "major"}],
        "missed_candidates": [],
    }
    assert agent._needs_auto_refine(high_hard_mag, round_no=1) is True
    assert agent._needs_auto_refine(high_hard_mag, round_no=2) is False

    high_hard_page = {
        "precision_rate": 0.95,
        "recall_rate": 0.91,
        "flagged_items": [{"issue": "locator 页码错误，应为第3页", "severity": "major"}],
        "missed_candidates": [],
    }
    assert agent._needs_auto_refine(high_hard_page, round_no=1) is True
    assert agent._needs_auto_refine(high_hard_page, round_no=2) is False

    # 3. Low score below threshold -> round 1 and round 2 both return True unless no improvement above usable floor
    low_draft = {
        "precision_rate": 0.90,
        "recall_rate": 0.80,
        "flagged_items": [],
        "missed_candidates": [],
    }
    assert agent._needs_auto_refine(low_draft, round_no=1) is True
    assert agent._needs_auto_refine(low_draft, round_no=2) is True

    usable_stagnant = {
        "precision_rate": 0.94,
        "recall_rate": 0.89,
        "flagged_items": [],
        "missed_candidates": [],
    }
    assert (
        agent._needs_auto_refine(usable_stagnant, round_no=2, prev_audit=usable_stagnant) is False
    )


def test_run_material_pipeline_sandbox_optimizations(tmp_path: Path):
    import json

    import pypdfium2 as pdfium

    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    pdf_buf = io.BytesIO()
    pdf_doc.save(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    material = {
        "material_id": "mat-sb-opt-1",
        "domain_code": "separator-coating",
        "material_type": "paper",
        "title": "沙箱优化测试文献",
        "file_name": "141.pdf",
        "file_bytes": pdf_bytes,
        "parsed_markdown": "## Page 1\n\nPE-Al2O3 shrinkage 5% at 140 C.",
        "reference_payload": {
            "curated_meta": {
                "file_name": "141.pdf",
                "title": "Original Paper Title",
                "doi": "10.1000/141",
                "year": "2024",
                "venue": "Journal of Power Sources",
            },
            "curated_rows": [{"bare": {"Material": "PE"}, "modified": {"Shrinkage": "5%"}}],
            "cleaning_warnings": [],
        },
    }
    domain_info = {
        "domain_code": "separator-coating",
        "name": "电池隔膜",
        "description": "锂电池隔膜",
        "focus_hints": "热收缩率",
        "standard_metrics": "热收缩率 (%)",
        "formulation_slots": "基底材质、涂覆填料",
    }
    settings = {
        "auto_refine_rounds": 0,
        "agent_profiles": {},
    }

    inspected: dict[str, dict] = {}

    def _sandbox_inspecting_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ) -> tuple[dict, dict]:
        sb_dir = tmp_path / f"sb_{stage}_{len(inspected)}"
        sb_dir.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb_dir)

        has_png = (sb_dir / "source" / "page_images" / "page-001.png").is_file()
        has_img_dir = (sb_dir / "source" / "page_images").exists()
        curated_path = sb_dir / "source" / "curated_reference.json"
        curated_meta_keys = None
        if curated_path.is_file():
            curated_data = json.loads(curated_path.read_text(encoding="utf-8"))
            curated_meta_keys = set((curated_data.get("curated_meta") or {}).keys())

        inspected[stage] = {
            "has_png": has_png,
            "has_img_dir": has_img_dir,
            "curated_meta_keys": curated_meta_keys,
        }

        if stage == "material_extract":
            unclosed = sample_three_layer("未闭合草稿")
            unclosed["measurements"][0]["unit_id"] = "u999"
            return unclosed, {"stage": stage}
        if stage == "material_closure_repair":
            return sample_three_layer("闭合修复草稿"), {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.98,
                "recall_rate": 0.96,
                "summary": "passed",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    draft, audit, _ = agent.run_material_pipeline(
        material,
        domain_info,
        settings,
        run_options={"refine_mode": "thorough"},
        runner=_sandbox_inspecting_runner,
    )

    assert schemas.validate_three_layer(draft) == []
    assert audit["precision_rate"] == 0.98

    assert "material_extract" in inspected
    assert "material_closure_repair" in inspected
    assert "material_audit" in inspected

    for st in ("material_extract", "material_audit"):
        assert inspected[st]["has_png"] is True
        assert inspected[st]["curated_meta_keys"] == {"original_title", "doi", "year", "venue"}

    assert inspected["material_closure_repair"]["has_img_dir"] is False
    assert inspected["material_closure_repair"]["has_png"] is False
