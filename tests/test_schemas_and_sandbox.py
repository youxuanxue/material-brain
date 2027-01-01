"""Tests for orthogonal 3-layer schemas, SSRF guard, and restricted claude CLI sandbox."""

from __future__ import annotations

import copy
import http.client
import io
import json
import socket
import tempfile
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


def test_parser_pdf_si_discovery_merge_and_upload_pairing(tmp_path: Path):
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / "141.pdf").write_bytes(b"%PDF-1.4 main")
    (corpus_dir / "141-si.pdf").write_bytes(b"%PDF-1.4 si")
    (corpus_dir / "142.pdf").write_bytes(b"%PDF-1.4 solo")
    (corpus_dir / "notes.txt").write_text("ignore", encoding="utf-8")

    corpus = parser.discover_pdf_corpus(corpus_dir)
    assert list(corpus.keys()) == ["141.pdf", "142.pdf"]
    assert corpus["141.pdf"]["si"] == corpus_dir / "141-si.pdf"
    assert corpus["142.pdf"]["si"] is None

    merged_pages, fulltext, si_list, main_count = parser.merge_main_and_si_pages(
        ["## Page 1\n\nMain body"], ["## Page 1\n\nSI table"], "141-SI.pdf"
    )
    assert main_count == 1
    assert len(merged_pages) == 2
    assert len(si_list) == 1
    assert "## Page 2 (Supporting Information: 141-SI.pdf Page 1)" in fulltext

    paired = parser.pair_uploaded_files(
        [
            ("141-SI.pdf", b"si-bytes"),
            ("141.pdf", b"main-bytes"),
            ("142.pdf", b"solo-bytes"),
            ("orphan-SI.pdf", b"orphan-si"),
        ]
    )
    assert [p["file_name"] for p in paired] == ["141.pdf", "142.pdf", "orphan-SI.pdf"]
    assert paired[0]["si_file_name"] == "141-SI.pdf"
    assert paired[0]["si_bytes"] == b"si-bytes"
    assert paired[1]["si_file_name"] is None
    assert paired[2]["si_file_name"] is None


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
        run_options={"refine_mode": "thorough", "extract_mode": "single"},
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


def _make_docx_with_styles(doc_xml: str, styles_xml: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
        if styles_xml is not None:
            zf.writestr("word/styles.xml", styles_xml)
    return buf.getvalue()


def test_docx_heading_styles_lists_and_page_splitting():
    import re

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:style w:type="paragraph" w:styleId="Normal">'
        '<w:name w:val="Normal"/>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="Heading1">'
        '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="CustomH1">'
        '<w:name w:val="章标题"/><w:basedOn w:val="Heading1"/>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="ZhHeading2">'
        '<w:name w:val="标题 2"/><w:basedOn w:val="Normal"/>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="Heading4">'
        '<w:name w:val="heading 4"/><w:pPr><w:outlineLvl w:val="3"/></w:pPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="TOCHeading">'
        '<w:name w:val="TOC Heading"/><w:basedOn w:val="Heading1"/>'
        '<w:pPr><w:outlineLvl w:val="9"/></w:pPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="ListBullet">'
        '<w:name w:val="List Bullet"/>'
        "</w:style>"
        "</w:styles>"
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:pPr><w:pStyle w:val="TOCHeading"/></w:pPr><w:r><w:t>目录</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="CustomH1"/></w:pPr><w:r><w:t>一、硫化体系机理</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="ZhHeading2"/></w:pPr><w:r><w:t>1.1 促进剂协同</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:outlineLvl w:val="2"/></w:pPr><w:r><w:t>1.1.1 直接大纲三级</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading4"/></w:pPr><w:r><w:t>四级小标题</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        "<w:r><w:t>编号列表项 A</w:t></w:r></w:p>"
        '<w:p><w:pPr><w:pStyle w:val="ListBullet"/></w:pPr>'
        "<w:r><w:t>样式列表项 B</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>第一行</w:t><w:br/><w:t>第二行</w:t></w:r></w:p>"
        "</w:body></w:document>"
    )
    pages, full = parser.parse_source_bytes(
        "mech.docx", _make_docx_with_styles(doc_xml, styles_xml)
    )
    assert len(pages) == 1
    assert "### 一、硫化体系机理" in full
    assert "#### 1.1 促进剂协同" in full
    assert "##### 1.1.1 直接大纲三级" in full
    assert "###### 四级小标题" in full
    # TOCHeading (outlineLvl=9) must NOT become a heading
    assert "### 目录" not in full
    assert "\n目录\n" in full
    # List markers and <w:br/> line breaks preserved
    assert "- 编号列表项 A" in full
    assert "- 样式列表项 B" in full
    assert "第一行\n第二行" in full
    # No heading collides with `## Page N`
    h2_lines = re.findall(r"^## (.+)$", full, re.M)
    assert h2_lines == ["Page 1"]

    # XXE guard on word/styles.xml
    xxe_styles = '<!DOCTYPE foo [<!ENTITY xxe "boom">]><w:styles/>'
    with pytest.raises(parser.SourceParseError, match="XML 实体"):
        parser.parse_source_bytes("xxe-style.docx", _make_docx_with_styles(doc_xml, xxe_styles))

    # _split_text_pages prefers heading boundaries and preserves parent section context
    long_doc = "\n\n".join(
        [
            "### 第一章 硫化体系",
            "#### 1.1 氧化锌活化",
            "活化机理正文。" * 40,
            "#### 1.2 促进剂吸附",
            "吸附机理正文。" * 40,
            "### 第二章 填料网络",
            "#### 2.1 白炭黑偶联",
            "偶联机理正文。" * 30,
        ]
    )
    split_pages = parser._split_text_pages(long_doc, chars_per_page=380)
    assert len(split_pages) >= 2
    # Page 2 starts cleanly at a heading (1.2) and inherits active parent chapter (第一章 硫化体系)
    assert "> [续接章节：第一章 硫化体系]" in split_pages[1]
    assert "#### 1.2 促进剂吸附" in split_pages[1]
    # No page ends with an orphaned heading
    for pg in split_pages:
        non_empty = [ln.strip() for ln in pg.splitlines() if ln.strip()]
        assert not re.match(r"^#{3,6}\s+", non_empty[-1])

    # Real Dr. Wu.docx regression check (when local Archive fixture is available)
    dr_wu_path = Path("/Users/feng/Codes/ai4mater/Archive/EPDM橡胶中添加剂相互作用关系-Dr. Wu.docx")
    if dr_wu_path.is_file():
        dw_pages, dw_full = parser.parse_source_bytes(dr_wu_path.name, dr_wu_path.read_bytes())
        assert len(re.findall(r"^### .+$", dw_full, re.M)) == 7
        assert len(re.findall(r"^#### .+$", dw_full, re.M)) == 13
        assert len(re.findall(r"^\| ---", dw_full, re.M)) == 4
        assert all(m.startswith("Page ") for m in re.findall(r"^## (.+)$", dw_full, re.M))
        assert len(dw_pages) >= 2


def test_expert_note_closure_evidence_basis_and_prompts(tmp_path: Path):
    import json

    assert "expert_note" in schemas.MATERIAL_TYPES
    assert schemas.EVIDENCE_BASIS_VALUES == (
        "experimental",
        "mechanistic_prior",
        "literature_review",
    )
    assert set(schemas.EVIDENCE_BASIS_LABELS.keys()) == set(schemas.EVIDENCE_BASIS_VALUES)

    # Inference defaults for legacy findings without evidence_basis
    assert schemas.infer_evidence_basis({"measurement_ids": ["m1"]}, material_type="paper") == (
        "experimental"
    )
    assert schemas.infer_evidence_basis({"measurement_ids": []}, material_type="expert_note") == (
        "mechanistic_prior"
    )
    assert schemas.infer_evidence_basis({"measurement_ids": []}, material_type="paper") == (
        "literature_review"
    )
    assert (
        schemas.infer_evidence_basis(
            {"evidence_basis": "mechanistic_prior", "measurement_ids": ["m1"]},
            material_type="paper",
        )
        == "mechanistic_prior"
    )

    # Expert note with empty samples & empty measurements passes validation cleanly
    expert_doc = {
        "title": "EPDM 添加剂相互作用机理笔记",
        "abstract_zh": "总结硫磺硫化 EPDM 中 ZnO、促进剂、填料与防老剂的交互作用机理。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "炭黑如何影响促进剂有效浓度？",
                "design": "定性机理归纳（无实测样品）",
                "summary": "高比表面积炭黑吸附极性促进剂，可能延迟焦烧并改变有效交联密度。",
                "limit_text": "具体效应取决于炭黑比表面积与表面含氧基团，非必然单调。",
                "samples": [],
            }
        ],
        "measurements": [],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "高比表面积炭黑对极性促进剂的吸附会降低基体中有效促进剂浓度。",
                "conditions": "硫磺硫化 EPDM 体系，炭黑高比表面积工况",
                "assessment": "supported_limited",
                "assessment_rationale": "专家长期配方经验总结，需按具体牌号实验验证。",
                "evidence_basis": "mechanistic_prior",
                "measurement_ids": [],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 1,
                "section": "三、填料与硫化体系的相互作用 / 3.1 炭黑与促进剂",
                "quote": "炭黑表面吸附极性促进剂，导致基体中有效促进剂浓度下降。",
                "evidence_role": "supports",
            }
        ],
    }
    assert schemas.validate_three_layer(expert_doc) == []

    # Invalid evidence_basis rejected
    bad_eb = json.loads(json.dumps(expert_doc))
    bad_eb["findings"][0]["evidence_basis"] = "guessed_prior"
    assert any("evidence_basis" in e for e in schemas.validate_three_layer(bad_eb))

    # Empty string evidence_basis rejected
    bad_eb_empty = json.loads(json.dumps(expert_doc))
    bad_eb_empty["findings"][0]["evidence_basis"] = ""
    assert any("evidence_basis" in e for e in schemas.validate_three_layer(bad_eb_empty))

    # Legacy document without evidence_basis stays valid
    legacy_doc = sample_three_layer()
    assert "evidence_basis" not in legacy_doc["findings"][0]
    assert schemas.validate_three_layer(legacy_doc) == []

    # Pipeline prompt injection & auto-refine guard for expert_note
    seen_prompts: dict[str, str] = {}
    extract_calls = 0

    def _expert_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        nonlocal extract_calls
        seen_prompts[stage] = prompt
        if stage == "material_extract":
            extract_calls += 1
            return expert_doc, {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.94,
                "recall_rate": 0.88,
                "summary": "机理完整，原文无实测数据。",
                "flagged_items": [],
                "missed_candidates": [
                    {"description": "原文缺少实测数据与图表读数", "page": 1, "quote": "无"}
                ],
            }, {"stage": stage}
        raise AssertionError(f"unexpected stage: {stage}")

    draft, audit, _ = agent.run_material_pipeline(
        {
            "material_id": "mat-expert-1",
            "domain_code": "elastomer-compound",
            "material_type": "expert_note",
            "title": "EPDM 机理笔记",
            "parsed_markdown": "## Page 1\n\n### 三、填料\n\n#### 3.1 炭黑与促进剂\n\n机理正文。",
        },
        {
            "domain_code": "elastomer-compound",
            "name": "弹性体混炼胶配方",
            "description": "弹性体混炼胶",
            "focus_hints": "硫化流变与压缩永久变形",
            "standard_metrics": "拉伸强度 (MPa)",
            "formulation_slots": "生胶、填料、硫化剂",
        },
        {"auto_refine_rounds": 2, "agent_profiles": {}},
        run_options={"refine_mode": "thorough", "extract_mode": "single"},
        runner=_expert_runner,
    )
    assert draft["measurements"] == []
    assert draft["study_units"][0]["samples"] == []
    assert "expert_note" in seen_prompts["material_extract"]
    assert "mechanistic_prior" in seen_prompts["material_extract"]
    assert "严禁" in seen_prompts["material_extract"]
    assert "expert_note" in seen_prompts["material_audit"]
    assert "recall_rate" in seen_prompts["material_audit"]
    # Should NOT trigger wasteful auto-refine when audit only notes missing measurements/charts
    assert extract_calls == 1
    assert audit["auto_refined_rounds"] == 0

    # Negative: if expert_note audit flags a real defect (e.g., forged samples), auto-refine DOES trigger
    assert (
        agent._needs_auto_refine(
            {
                "precision_rate": 0.85,
                "recall_rate": 0.90,
                "flagged_items": [{"issue": "草稿在无实测原文中伪造了 5 个概念样品"}],
                "missed_candidates": [],
            },
            round_no=1,
            material_type="expert_note",
        )
        is True
    )

    # rd_plan sandbox findings.tsv carries evidence_basis column
    captured_tsv = {}

    def _plan_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        sb = tmp_path / "rd_plan_sb"
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        captured_tsv["findings"] = (sb / "source" / "findings.tsv").read_text(encoding="utf-8")
        captured_tsv["expert_card"] = json.loads(
            (sb / "source" / "materials" / "mat-expert-1.json").read_text(encoding="utf-8")
        )
        return {
            "generated_title": "EPDM 促进剂吸附抑制验证",
            "hypothesis": "调节炭黑与促进剂配比",
            "evidence_citations": [
                {"material_id": "mat-expert-1", "item_id": "f1", "relevance": "机理先验"}
            ],
            "experimental_matrix": [
                {
                    "sample_name": "E1",
                    "role": "实验组",
                    "formulation_or_process": "EPDM 100 + CB 50 + CBS 1.5",
                    "expected_effect": "稳定焦烧",
                }
            ],
            "test_protocol": "170°C MDR",
            "success_criteria": [
                {"metric": "焦烧时间 ts2", "target": ">= 2.0", "unit": "min", "method": "MDR"}
            ],
            "risk_boundaries": "机理先验需实验验证",
        }, {"stage": stage}

    agent.run_rd_plan_pipeline(
        {"task_id": "MB-RD-9999", "domain_code": "elastomer-compound", "goal_input": "优化焦烧"},
        {
            "domain_code": "elastomer-compound",
            "name": "弹性体混炼胶配方",
            "description": "弹性体",
            "focus_hints": "焦烧",
            "standard_metrics": "焦烧时间 ts2 (min)",
            "formulation_slots": "生胶、填料",
        },
        [
            {
                "material_id": "mat-expert-1",
                "title": "EPDM 机理笔记",
                "material_type": "expert_note",
                "three_layer_draft": expert_doc,
            },
            {
                "material_id": "mat-legacy-1",
                "title": "存量实测论文",
                "material_type": "paper",
                "three_layer_draft": legacy_doc,
            },
        ],
        {"agent_profiles": {}},
        runner=_plan_runner,
    )
    lines = captured_tsv["findings"].splitlines()
    assert lines[0] == (
        "material_id\tdomain_code\tfinding_id\trelation\tassessment\tevidence_basis\tstatement\tconditions\tclaim_type\tapplicable_scope\tconfounder_note"
    )
    assert any(
        "mat-expert-1\telastomer-compound\tf1\tsupports\tsupported_limited\tmechanistic_prior\t"
        in ln
        for ln in lines
    )
    assert any(
        "mat-legacy-1\telastomer-compound\tf1\tsupports\tsupported\texperimental\t" in ln
        for ln in lines
    )
    assert captured_tsv["expert_card"]["findings"][0]["evidence_basis"] == "mechanistic_prior"


def test_structured_ingredients_process_params_sample_type_and_data_origin_validation():
    # Legacy doc without any PR 5 optional fields remains 100% valid
    legacy = sample_three_layer("存量兼容验证")
    assert schemas.validate_three_layer(legacy) == []

    # Rich structured sample with ingredients, process_params, sample_type, and data_origin
    doc = sample_three_layer("EPDM 结构化配方")
    s0 = doc["study_units"][0]["samples"][0]
    s0["sample_type"] = "formulation"
    s0["ingredients"] = [
        {
            "name": "EPDM",
            "role": "基体生胶",
            "grade": "Keltan 6950C",
            "amount_text": "100",
            "unit": "phr",
            "is_variable": False,
        },
        {
            "name": "炭黑 N330",
            "role": "补强填料",
            "grade": "N330",
            "amount_text": "50",
            "unit": "phr",
            "is_variable": True,
        },
        {
            "name": "氧化锌",
            "role": "活化剂",
            "grade": "工业级",
            "amount_text": "5",
            "unit": "phr",
            "is_variable": False,
        },
    ]
    s0["process_params"] = [
        {"stage": "硫化", "param": "温度", "value_text": "180 → 150", "unit": "°C"},
        {"stage": "硫化", "param": "时间", "value_text": "1.25 t90", "unit": "min"},
    ]
    doc["study_units"][0]["samples"][1]["sample_type"] = "precursor"
    doc["measurements"][0]["data_origin"] = "plot_estimated"
    assert schemas.validate_three_layer(doc) == []

    # Verify OpenAI strict=False & additionalProperties=False schema invariants on new items
    sample_props = schemas.THREE_LAYER_SCHEMA["properties"]["study_units"]["items"]["properties"][
        "samples"
    ]["items"]["properties"]
    assert sample_props["ingredients"]["items"]["additionalProperties"] is False
    assert sample_props["process_params"]["items"]["additionalProperties"] is False
    assert set(sample_props["sample_type"]["enum"]) == set(schemas.SAMPLE_TYPE_VALUES)
    meas_props = schemas.THREE_LAYER_SCHEMA["properties"]["measurements"]["items"]["properties"]
    assert set(meas_props["data_origin"]["enum"]) == set(schemas.DATA_ORIGIN_VALUES)

    # Negative validation checks
    bad_st = copy.deepcopy(doc)
    bad_st["study_units"][0]["samples"][0]["sample_type"] = "invalid_type"
    assert any("sample_type" in e for e in schemas.validate_three_layer(bad_st))

    bad_ing_name = copy.deepcopy(doc)
    bad_ing_name["study_units"][0]["samples"][0]["ingredients"][0]["name"] = "   "
    assert any(
        "ingredients[0]" in e and "name" in e for e in schemas.validate_three_layer(bad_ing_name)
    )

    bad_ing_bool = copy.deepcopy(doc)
    bad_ing_bool["study_units"][0]["samples"][0]["ingredients"][0]["is_variable"] = "yes"
    assert any("is_variable" in e for e in schemas.validate_three_layer(bad_ing_bool))

    bad_ing_extra = copy.deepcopy(doc)
    bad_ing_extra["study_units"][0]["samples"][0]["ingredients"][0]["extra_col"] = "x"
    assert any("未知字段" in e for e in schemas.validate_three_layer(bad_ing_extra))

    bad_pp = copy.deepcopy(doc)
    bad_pp["study_units"][0]["samples"][0]["process_params"][0]["value_text"] = ""
    assert any(
        "process_params[0]" in e and "value_text" in e for e in schemas.validate_three_layer(bad_pp)
    )

    bad_origin = copy.deepcopy(doc)
    bad_origin["measurements"][0]["data_origin"] = "guessed"
    assert any("data_origin" in e for e in schemas.validate_three_layer(bad_origin))

    # infer_data_origin fallback logic
    assert (
        schemas.infer_data_origin({"conditions": "150°C（图表读数估算，约值）"}) == "plot_estimated"
    )
    assert schemas.infer_data_origin({"value_text": "≈12.5", "conditions": ""}) == "plot_estimated"
    assert schemas.infer_data_origin({"conditions": "Arrhenius 模型预测值"}) == "model_predicted"
    assert schemas.infer_data_origin({"conditions": "公式推导计算"}) == "derived"
    assert schemas.infer_data_origin({"conditions": "160°C, 20 min"}) == "table_measured"


def test_sanitize_three_layer_metrics_and_strip_unit_parens():
    assert schemas.strip_metric_unit_parens("撕裂强度 (N/mm)") == ("撕裂强度", "N/mm")
    assert schemas.strip_metric_unit_parens("撕裂强度 (kN/m)") == ("撕裂强度", "kN/m")
    assert schemas.strip_metric_unit_parens("拉伸强度（MPa）") == ("拉伸强度", "MPa")
    assert schemas.strip_metric_unit_parens("最大转矩 MH (dN·m)") == ("最大转矩 MH", "dN·m")
    assert schemas.strip_metric_unit_parens("断裂伸长率 (%)") == ("断裂伸长率", "%")
    assert schemas.strip_metric_unit_parens("透气度 (s/100 mL)") == ("透气度", "s/100 mL")

    # Non-unit qualifiers must NOT be stripped
    assert schemas.strip_metric_unit_parens("热收缩率 (MD)") == ("热收缩率 (MD)", "")
    assert schemas.strip_metric_unit_parens("拉伸强度 (纵向)") == ("拉伸强度 (纵向)", "")
    assert schemas.strip_metric_unit_parens("撕裂强度 (Die C)") == ("撕裂强度 (Die C)", "")
    assert schemas.strip_metric_unit_parens("压缩永久变形 (120°C)") == ("压缩永久变形 (120°C)", "")
    assert schemas.humanize_metric("透气度 (Gurley)") == "透气度"
    assert schemas.humanize_metric("撕裂强度 (kN/m)") == "撕裂强度"

    doc = sample_three_layer("指标清洗测试")
    doc["measurements"][0]["metric"] = "撕裂强度 (N/mm)"
    doc["measurements"][0]["unit"] = ""
    doc["measurements"][0]["conditions"] = "室温（图表读数估算，约值）"
    doc["measurements"].append(
        {
            "measurement_id": "m2",
            "unit_id": "u1",
            "sample_id": "s2",
            "metric": "拉伸强度 (MPa)",
            "value_text": "18.4",
            "unit": "MPa",
            "conditions": "23°C",
            "baseline_delta": "",
            "locator_ids": ["L1"],
        }
    )
    schemas.sanitize_three_layer_metrics(doc)
    assert doc["measurements"][0]["metric"] == "撕裂强度"
    assert doc["measurements"][0]["unit"] == "N/mm"
    assert doc["measurements"][0]["data_origin"] == "plot_estimated"
    assert doc["measurements"][1]["metric"] == "拉伸强度"
    assert doc["measurements"][1]["unit"] == "MPa"
    assert doc["measurements"][1]["data_origin"] == "table_measured"


def test_fast_mode_render_images_decoupled_and_targeted_flag_repair(tmp_path: Path):
    import pypdfium2 as pdfium

    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    pdf_buf = io.BytesIO()
    pdf_doc.save(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    domain_info = {
        "domain_code": "elastomer-compound",
        "name": "弹性体混炼胶配方",
        "description": "EPDM 橡胶",
        "focus_hints": "拉伸/撕裂/硫化",
        "standard_metrics": "拉伸强度 (MPa)、撕裂强度 (N/mm)",
        "formulation_slots": "生胶、填料、硫化剂",
    }
    material = {
        "material_id": "mat-fast-img",
        "domain_code": "elastomer-compound",
        "material_type": "paper",
        "title": "EPDM 读图与定点修复测试",
        "source_uri": "",
        "file_name": "epdm.pdf",
        "file_bytes": pdf_bytes,
        "parsed_markdown": "## Page 1\nEPDM tear strength 48.5 N/mm\n",
    }
    settings = {"auto_refine_rounds": 2, "agent_profiles": {}}

    # 1. fast mode defaults to render_images=True for PDF AND triggers 1 targeted repair on flagged_items (no 2nd audit!)
    observed_calls: list[dict] = []

    def _flagged_fast_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        sb = tmp_path / f"fast_flag_{len(observed_calls)}"
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        has_png = (sb / "source" / "page_images" / "page-001.png").is_file()
        has_flagged_file = (sb / "source" / "flagged_items.json").is_file()
        observed_calls.append(
            {"stage": stage, "has_png": has_png, "has_flagged_file": has_flagged_file}
        )
        if stage == "material_extract":
            if has_flagged_file:
                assert schema == schemas.FAST_REPAIR_PATCH_SCHEMA
                assert settings["agent_profiles"]["material_extract"]["effort"] == "low"
                base = sample_three_layer("修正后")
                m0 = copy.deepcopy(base["measurements"][0])
                m0["metric"] = "撕裂强度 (N/mm)"
                m0["unit"] = ""
                m0["value_text"] = "48.5"
                return {
                    "upsert_locators": [],
                    "sample_updates": [],
                    "upsert_measurements": [m0],
                    "remove_measurement_ids": [],
                    "upsert_observations": [],
                    "remove_observation_ids": [],
                    "upsert_findings": [],
                    "remove_finding_ids": [],
                }, {"stage": stage}
            d = sample_three_layer("初稿")
            d["measurements"][0]["metric"] = "撕裂强度 (N/mm)"
            d["measurements"][0]["unit"] = ""
            d["measurements"][0]["value_text"] = "99.9"
            return d, {"stage": stage}
        if stage == "material_audit":
            return {
                "precision_rate": 0.90,
                "recall_rate": 0.95,
                "summary": "发现 1 处数值错位",
                "flagged_items": [
                    {
                        "target_id": "m1",
                        "issue": "撕裂强度误写为 99.9，原文为 48.5",
                        "page": 1,
                        "suggested_fix": "改为 48.5 N/mm",
                    }
                ],
                "missed_candidates": [],
            }, {"stage": stage}
        raise AssertionError(f"Unexpected stage: {stage}")

    draft, audit, provs = agent.run_material_pipeline(
        material,
        domain_info,
        settings,
        run_options={"refine_mode": "fast"},
        runner=_flagged_fast_runner,
    )
    assert [c["stage"] for c in observed_calls] == [
        "material_extract",
        "material_audit",
        "material_extract",
    ]
    assert observed_calls[0]["has_png"] is True
    assert observed_calls[1]["has_png"] is True
    assert observed_calls[2]["has_flagged_file"] is True
    assert draft["measurements"][0]["value_text"] == "48.5"
    assert draft["measurements"][0]["metric"] == "撕裂强度"
    assert draft["measurements"][0]["unit"] == "N/mm"
    assert audit["auto_refined_rounds"] == 1
    assert audit["fast_flag_repaired"] is True
    assert len(provs) == 3

    # 2. Explicit render_images=False disables PDF page rendering; expert_note auto-skips rendering
    seen_png: list[bool] = []
    clean_seq = [0]

    def _clean_runner(prompt, schema, sandbox_setup, settings, *, stage="agent"):
        sb = tmp_path / f"clean_{clean_seq[0]}"
        clean_seq[0] += 1
        sb.mkdir(parents=True, exist_ok=True)
        sandbox_setup(sb)
        seen_png.append((sb / "source" / "page_images" / "page-001.png").is_file())
        if stage == "material_extract":
            return sample_three_layer("干净草稿"), {"stage": stage}
        return {
            "precision_rate": 0.98,
            "recall_rate": 0.96,
            "summary": "通过",
            "flagged_items": [],
            "missed_candidates": [],
        }, {"stage": stage}

    _, audit_off, _ = agent.run_material_pipeline(
        material,
        domain_info,
        settings,
        run_options={"refine_mode": "fast", "render_images": False},
        runner=_clean_runner,
    )
    assert seen_png == [False, False]
    assert audit_off["auto_refined_rounds"] == 0
    assert "fast_flag_repaired" not in audit_off

    seen_png.clear()
    expert_mat = {**material, "material_id": "mat-exp-pdf", "material_type": "expert_note"}
    agent.run_material_pipeline(
        expert_mat,
        domain_info,
        settings,
        run_options={"refine_mode": "fast"},
        runner=_clean_runner,
    )
    assert seen_png == [False, False]


def test_rd_plan_compact_card_preserves_ingredients_process_params_and_data_origin():
    doc = sample_three_layer("结构化配方卡片")
    doc["study_units"][0]["samples"][0]["sample_type"] = "formulation"
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "EPDM",
            "role": "基体生胶",
            "grade": "Keltan 6950C",
            "amount_text": "100",
            "unit": "phr",
            "is_variable": False,
        }
    ]
    doc["study_units"][0]["samples"][0]["process_params"] = [
        {"stage": "硫化", "param": "温度", "value_text": "170", "unit": "°C"}
    ]
    doc["measurements"][0]["data_origin"] = "model_predicted"

    captured: dict = {}

    def _plan_runner(prompt, schema, sandbox_setup, settings, *, stage="agent"):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            sandbox_setup(wd)
            captured["card"] = json.loads(
                (wd / "source" / "materials" / "mat-s1.json").read_text(encoding="utf-8")
            )
            captured["meas_tsv"] = (wd / "source" / "measurements.tsv").read_text(encoding="utf-8")
        return {
            "generated_title": "EPDM 配方优化方案",
            "hypothesis": "调节生胶牌号",
            "evidence_citations": [],
            "experimental_matrix": [
                {
                    "sample_name": "E1",
                    "role": "实验组",
                    "formulation_or_process": "EPDM 100 phr",
                    "expected_effect": "稳定性能",
                }
            ],
            "test_protocol": "170°C MDR",
            "success_criteria": [
                {"metric": "拉伸强度", "target": ">= 15", "unit": "MPa", "method": "ASTM D412"}
            ],
            "risk_boundaries": "模型预测值需实测复核",
        }, {"stage": stage}

    agent.run_rd_plan_pipeline(
        {"task_id": "MB-RD-8888", "domain_code": "elastomer-compound", "goal_input": "优化配方"},
        {
            "domain_code": "elastomer-compound",
            "name": "弹性体混炼胶配方",
            "description": "弹性体",
            "focus_hints": "拉伸",
            "standard_metrics": "拉伸强度 (MPa)",
            "formulation_slots": "生胶、填料",
        },
        [
            {
                "material_id": "mat-s1",
                "title": "结构化配方论文",
                "material_type": "paper",
                "three_layer_draft": doc,
            }
        ],
        {"agent_profiles": {}},
        runner=_plan_runner,
    )
    sample0 = captured["card"]["study_units"][0]["samples"][0]
    assert sample0["sample_type"] == "formulation"
    assert sample0["ingredients"][0]["grade"] == "Keltan 6950C"
    assert sample0["process_params"][0]["value_text"] == "170"
    assert captured["card"]["measurements"][0]["data_origin"] == "model_predicted"
    assert "data_origin" in captured["meas_tsv"].splitlines()[0]
    assert "\tmodel_predicted" in captured["meas_tsv"]


def test_step_a_schema_additional_properties_and_vocabularies():
    def _check_objects(node, path="root"):
        if isinstance(node, dict):
            node_type = node.get("type")
            is_obj = node_type == "object" or (
                isinstance(node_type, list) and "object" in node_type
            )
            if is_obj and "properties" in node:
                assert node.get("additionalProperties") is False, (
                    f"{path} missing additionalProperties: False"
                )
            for k, v in node.items():
                _check_objects(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _check_objects(item, f"{path}[{i}]")

    _check_objects(schemas.THREE_LAYER_SCHEMA)
    assert set(schemas.MEASUREMENT_OBJECT_VALUES) == set(schemas.MEASUREMENT_OBJECT_LABELS)
    assert set(schemas.TEST_SYSTEM_TYPES) == set(schemas.TEST_SYSTEM_TYPE_LABELS)
    assert set(schemas.METRIC_DIRECTION_VALUES) == set(schemas.METRIC_DIRECTION_LABELS)
    assert set(schemas.CLAIM_TYPE_VALUES) == set(schemas.CLAIM_TYPE_LABELS)


def test_step_a_validation_and_referential_closure():
    # Legacy doc without any Step A fields must still pass
    legacy = sample_three_layer("存量兼容测试")
    assert schemas.validate_three_layer(legacy) == []

    # Full Step A doc
    doc = sample_three_layer("Step A 全字段测试")
    doc["test_systems"] = [
        {
            "system_id": "TS1",
            "name": "LFP/Li 半电池",
            "system_type": "half_cell",
            "cathode": "LiFePO4/Al",
            "anode": "Li metal",
            "electrolyte": "1M LiPF6 EC/DMC",
            "test_conditions": "0.5C, 25°C, 2.5-4.0V",
            "missing_info": "未说明电解液注入量",
        }
    ]
    doc["study_units"][0]["confounders"] = "涂层厚度与负载量同步变化"
    doc["study_units"][0]["missing_params"] = ["涂覆层孔隙率", "热收缩保温时长"]
    doc["study_units"][0]["samples"][0]["modification_tags"] = ["陶瓷涂覆", "单面改性"]
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "Al2O3",
            "role": "功能填料",
            "grade": "AKP-30",
            "specs": "D50=300 nm, BET=7 m2/g",
            "amount_text": "80",
            "unit": "wt%",
            "is_variable": True,
        }
    ]
    doc["measurements"][0]["measurement_object"] = "composite_separator"
    doc["measurements"][0]["measurement_basis"] = "MD, 150°C 1h"
    doc["measurements"][0]["test_system_id"] = "TS1"
    doc["measurements"][0]["metric_direction"] = "lower_is_better"
    doc["findings"][0]["claim_type"] = "experimental_finding"
    doc["findings"][0]["applicable_scope"] = "150°C 以下常规锂电体系"
    doc["findings"][0]["confounder_note"] = "需控制涂覆厚度一致"
    assert schemas.validate_three_layer(doc) == []

    # Invalid test_system_id reference
    bad_ref = copy.deepcopy(doc)
    bad_ref["measurements"][0]["test_system_id"] = "TS_MISSING"
    errs = schemas.validate_three_layer(bad_ref)
    assert any("test_system_id" in e and "TS_MISSING" in e for e in errs)

    # Invalid enums and field types
    bad_enum = copy.deepcopy(doc)
    bad_enum["measurements"][0]["measurement_object"] = "unknown_obj"
    bad_enum["measurements"][0]["metric_direction"] = "sideways"
    bad_enum["findings"][0]["claim_type"] = "guess"
    bad_enum["study_units"][0]["missing_params"] = "not-a-list"
    errs2 = schemas.validate_three_layer(bad_enum)
    assert any("measurement_object" in e for e in errs2)
    assert any("metric_direction" in e for e in errs2)
    assert any("claim_type" in e for e in errs2)
    assert any("missing_params" in e for e in errs2)


def test_step_a_metric_direction_inference_and_quality_diagnostics():
    assert schemas.infer_metric_direction("热收缩率 (%)") == "lower_is_better"
    assert schemas.infer_metric_direction("ionic_conductivity") == "higher_is_better"
    assert schemas.infer_metric_direction("porosity") == "target_range"

    doc = sample_three_layer("质量诊断测试")
    doc["measurements"] = [
        {
            "measurement_id": "M1",
            "unit_id": "U1",
            "sample_id": "S1",
            "metric": "thermal_shrinkage",
            "value_text": "2.5",
            "unit": "%",
            "conditions": "150°C",
            "baseline_delta": "",
            "locator_ids": ["L1"],
        },
        {
            "measurement_id": "M2",
            "unit_id": "U1",
            "sample_id": "S1",
            "metric": "capacity_retention",
            "value_text": "92",
            "unit": "%",
            "conditions": "1C 200次循环",
            "baseline_delta": "",
            "metric_direction": "neutral",
            "locator_ids": ["L1"],
        },
    ]
    doc["findings"] = [
        {
            "finding_id": "F1",
            "unit_id": "U1",
            "relation_to_l1": "supports",
            "statement": "推测涂层抑制了热收缩",
            "conditions": "150°C",
            "assessment": "supported",
            "assessment_rationale": "作者推测",
            "evidence_basis": "experimental",
            "claim_type": "author_speculation",
            "measurement_ids": [],
            "locator_ids": ["L1"],
        }
    ]
    schemas.sanitize_three_layer_metrics(doc)
    # Missing metric_direction filled; existing valid metric_direction preserved
    assert doc["measurements"][0]["metric_direction"] == "lower_is_better"
    assert doc["measurements"][1]["metric_direction"] == "neutral"

    diag = schemas.diagnose_step_a_quality(doc)
    assert diag["ok"] is False
    assert diag["stats"]["measurements_count"] == 2
    assert any("measurement_basis" in w for w in diag["warnings"])
    assert any("test_system_id" in w for w in diag["warnings"])
    assert any("measurement_ids" in w for w in diag["warnings"])
    assert any("author_speculation" in w for w in diag["warnings"])


def test_step_a_agent_prompts_and_db_defaults():
    ext_tpl = agent.DEFAULT_AGENT_PROFILES["material_extract"]["default_prompt_template"]
    assert "未独立核实默认 unassessed" not in ext_tpl
    for kw in (
        "test_systems",
        "measurement_object",
        "measurement_basis",
        "metric_direction",
        "claim_type",
        "author_speculation",
        "specs",
        "derived",
    ):
        assert kw in ext_tpl

    audit_tpl = agent.DEFAULT_AGENT_PROFILES["material_audit"]["default_prompt_template"]
    assert "measurement_object" in audit_tpl
    assert "test_system_id" in audit_tpl
    assert "author_speculation" in audit_tpl

    plan_tpl = agent.DEFAULT_AGENT_PROFILES["rd_plan"]["default_prompt_template"]
    assert "test_systems" in plan_tpl
    assert "measurement_basis" in plan_tpl
    assert "author_speculation" in plan_tpl

    db_src = Path(db.__file__).read_text(encoding="utf-8")
    assert "SET 自熄时间" in db_src
    assert "剥离强度" in db_src
    assert "涂层负载量" in db_src
    assert "test_systems[]" in db_src


def test_export_splits_multi_object_metrics_and_annotates_basis_and_test_system(monkeypatch):
    from material_brain import export

    doc = sample_three_layer("多对象导出测试")
    doc["test_systems"] = [
        {
            "system_id": "TS1",
            "name": "LCO/Li半电池",
            "system_type": "half_cell",
        }
    ]
    doc["measurements"] = [
        {
            "measurement_id": "M1",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "porosity",
            "value_text": "40",
            "unit": "%",
            "conditions": "",
            "baseline_delta": "",
            "measurement_object": "substrate",
            "locator_ids": ["l1"],
        },
        {
            "measurement_id": "M2",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "porosity",
            "value_text": "52",
            "unit": "%",
            "conditions": "",
            "baseline_delta": "",
            "measurement_object": "composite_separator",
            "locator_ids": ["l1"],
        },
        {
            "measurement_id": "M3",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "thermal_shrinkage",
            "value_text": "2.1",
            "unit": "%",
            "conditions": "150°C",
            "baseline_delta": "",
            "measurement_object": "composite_separator",
            "measurement_basis": "MD, 1h",
            "locator_ids": ["l1"],
        },
        {
            "measurement_id": "M4",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "capacity_retention",
            "value_text": "91.5",
            "unit": "%",
            "conditions": "1C",
            "baseline_delta": "",
            "test_system_id": "TS1",
            "locator_ids": ["l1"],
        },
    ]

    monkeypatch.setattr(
        db,
        "_confirmed_materials",
        lambda conn, domain_code="", material_type="": [
            {
                "material_id": "MAT-EXP-1",
                "domain_name": "电池隔膜",
                "domain_names": ["电池隔膜"],
                "material_type": "paper",
                "title": "多对象测试论文",
                "three_layer_draft": doc,
            }
        ],
    )
    headers, rows = export.build_library_wide_table(None)
    assert "孔隙率(基膜/基底)" in headers
    assert "孔隙率(复合隔膜)" in headers
    assert "孔隙率" not in headers
    # Single-object metrics keep original name
    assert "热收缩率" in headers
    assert "容量保持率" in headers

    row0 = dict(zip(headers, rows[0], strict=True))
    assert row0["孔隙率(基膜/基底)"] == "40 %"
    assert row0["孔隙率(复合隔膜)"] == "52 %"
    assert "[MD, 1h]" in row0["热收缩率"]
    assert "[LCO/Li半电池]" in row0["容量保持率"]


def _assert_all_objects_closed(node: object, path: str = "root") -> None:
    if isinstance(node, dict):
        node_type = node.get("type")
        is_obj = node_type == "object" or (isinstance(node_type, list) and "object" in node_type)
        if is_obj:
            assert node.get("additionalProperties") is False, (
                f"{path} must set additionalProperties: False"
            )
        for k, v in node.items():
            _assert_all_objects_closed(v, f"{path}.{k}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _assert_all_objects_closed(item, f"{path}[{idx}]")


def test_step_a_plus_schema_strict_and_r2_r4_r6_r8_r9_r10():
    _assert_all_objects_closed(schemas.THREE_LAYER_SCHEMA)

    # R4: DATA_ORIGIN_VALUES & infer_data_origin
    assert "text_reported" in schemas.DATA_ORIGIN_VALUES
    assert "vendor_spec" in schemas.DATA_ORIGIN_VALUES
    assert schemas.DATA_ORIGIN_LABELS["text_reported"] == "正文报告"
    assert schemas.DATA_ORIGIN_LABELS["vendor_spec"] == "厂商/材料规格"
    assert schemas.infer_data_origin({"conditions": "商用规格"}) == "vendor_spec"
    assert schemas.infer_data_origin({"conditions": "供应商规格"}) == "vendor_spec"
    assert schemas.infer_data_origin({"conditions": "vendor_spec"}) == "vendor_spec"
    assert schemas.infer_data_origin({"conditions": "正文报告"}) == "text_reported"
    assert schemas.infer_data_origin({"conditions": "正文说明"}) == "text_reported"
    assert schemas.infer_data_origin({"conditions": "text_reported"}) == "text_reported"
    assert schemas.infer_data_origin({"value_text": "≈12.5", "conditions": ""}) == "plot_estimated"

    doc = sample_three_layer("Step A+ 综合测试")
    # R2: ingredients[].properties[]
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "PE 基膜",
            "role": "基膜",
            "grade": "Celgard 2400",
            "specs": "厚度 25 um, 孔隙率 41%",
            "amount_text": "1",
            "unit": "层",
            "is_variable": False,
            "properties": [
                {"prop": "厚度", "value_text": "25", "unit": "μm"},
                {"prop": "孔隙率", "value_text": "0", "unit": "%", "value_num": 0},
            ],
        }
    ]
    # R6: measurements value_num, is_approx, uncertainty, replicates
    doc["measurements"] = [
        {
            "measurement_id": "m1",
            "unit_id": "u1",
            "sample_id": "s2",
            "metric": "热收缩率",
            "value_text": "≈5.2",
            "unit": "%",
            "conditions": "140°C, 30 min",
            "baseline_delta": "-40 pct",
            "uncertainty": "0.3",
            "replicates": "n=3",
            "locator_ids": ["l1"],
        },
        {
            "measurement_id": "m2",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "厚度",
            "value_text": "approx. 25",
            "unit": "μm",
            "conditions": "厂商规格",
            "baseline_delta": "",
            "locator_ids": ["l1"],
        },
    ]
    # R10: observations[]
    doc["test_systems"] = [
        {"system_id": "ts1", "name": "对称电池", "system_type": "symmetric_cell"}
    ]
    doc["observations"] = [
        {
            "observation_id": "obs1",
            "unit_id": "u1",
            "sample_ids": ["s1", "s2"],
            "method": "FE-SEM",
            "observation_object": "coating_layer",
            "summary": "Al2O3 颗粒均匀覆盖 PE 表面微孔。",
            "conditions": "表面形貌",
            "test_system_id": "ts1",
            "locator_ids": ["l1"],
        }
    ]
    # R8 & R9: evidence_quality & observation_ids & author_speculation check
    doc["findings"] = [
        {
            "finding_id": "f1",
            "unit_id": "u1",
            "relation_to_l1": "supports",
            "statement": "Al2O3 涂层抑制热收缩。",
            "conditions": "140°C",
            "assessment": "supported",
            "assessment_rationale": "有对照实测与 SEM 形貌支撑",
            "evidence_quality": {
                "evidence_type": "定量实测+SEM表征",
                "control_adequacy": "有Bare PE对照",
                "repeatability": "n=3",
                "variable_control": "仅涂层变量",
                "consistency": "与形貌一致",
                "applicability": "140°C 30 min",
            },
            "claim_type": "experimental_finding",
            "measurement_ids": ["m1"],
            "observation_ids": ["obs1"],
            "locator_ids": ["l1"],
        },
        {
            "finding_id": "f2",
            "unit_id": "u1",
            "relation_to_l1": "qualifies",
            "statement": "推测极性基团增强了界面润湿。",
            "conditions": "常温",
            "assessment": "supported_limited",
            "assessment_rationale": "作者推测",
            "claim_type": "author_speculation",
            "measurement_ids": [],
            "locator_ids": ["l1"],
        },
    ]

    schemas.sanitize_three_layer_metrics(doc)
    assert schemas.validate_three_layer(doc) == []

    # Check sanitize results
    ing_props = doc["study_units"][0]["samples"][0]["ingredients"][0]["properties"]
    assert ing_props[0]["value_num"] == 25.0
    assert ing_props[1]["value_num"] == 0
    assert doc["measurements"][0]["data_origin"] == "plot_estimated"
    assert doc["measurements"][0]["is_approx"] is True
    assert doc["measurements"][0]["value_num"] == 5.2
    assert doc["measurements"][0]["value_text"] == "≈5.2"
    assert doc["measurements"][1]["data_origin"] == "vendor_spec"
    assert doc["measurements"][1]["is_approx"] is True
    assert doc["measurements"][1]["value_num"] == 25.0

    # Check diagnose_step_a_quality
    diag = schemas.diagnose_step_a_quality(doc)
    stats = diag["stats"]
    assert stats["observations_count"] == 1
    assert stats["ingredient_properties_count"] == 2
    assert stats["numeric_value_coverage"] == 1.0
    assert stats["evidence_quality_coverage"] == 0.5
    assert stats["speculation_overrated_count"] == 1
    assert any("supported_limited" in w for w in diag["warnings"])


def test_step_a_plus_validation_errors():
    # Invalid ingredient property
    bad_prop = sample_three_layer()
    bad_prop["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "PE",
            "role": "基膜",
            "grade": "",
            "amount_text": "1",
            "unit": "层",
            "is_variable": False,
            "properties": [{"prop": "", "value_text": "10", "unit": "μm", "value_num": True}],
        }
    ]
    errs = schemas.validate_three_layer(bad_prop)
    assert any("prop" in e for e in errs)
    assert any("value_num" in e for e in errs)

    # Invalid measurement numeric/approx/uncertainty/replicates types
    bad_meas = sample_three_layer()
    bad_meas["measurements"][0]["value_num"] = True
    bad_meas["measurements"][0]["is_approx"] = "yes"
    bad_meas["measurements"][0]["uncertainty"] = 0.5
    bad_meas["measurements"][0]["replicates"] = 3
    errs = schemas.validate_three_layer(bad_meas)
    assert any("value_num" in e for e in errs)
    assert any("is_approx" in e for e in errs)
    assert any("uncertainty" in e for e in errs)
    assert any("replicates" in e for e in errs)

    # Invalid evidence_quality
    bad_eq = sample_three_layer()
    bad_eq["findings"][0]["evidence_quality"] = {"evidence_type": 123, "unknown": "x"}
    errs = schemas.validate_three_layer(bad_eq)
    assert any("evidence_quality" in e and "未知字段" in e for e in errs)
    assert any("evidence_type" in e for e in errs)

    # Invalid observations & observation_ids closure
    bad_obs = sample_three_layer()
    bad_obs["observations"] = [
        {
            "observation_id": "obs1",
            "unit_id": "u1",
            "sample_ids": ["s999"],
            "method": "SEM",
            "observation_object": "invalid_obj",
            "summary": "断面形貌",
            "test_system_id": "ts_missing",
            "locator_ids": ["l999"],
        }
    ]
    bad_obs["findings"][0]["observation_ids"] = ["obs_missing"]
    errs = schemas.validate_three_layer(bad_obs)
    assert any("s999" in e for e in errs)
    assert any("observation_object" in e for e in errs)
    assert any("ts_missing" in e for e in errs)
    assert any("l999" in e for e in errs)
    assert any("obs_missing" in e for e in errs)


def test_step_a_plus_prompts_and_export(monkeypatch):
    from material_brain import export

    ext_tpl = agent.DEFAULT_AGENT_PROFILES["material_extract"]["default_prompt_template"]
    for kw in (
        "properties[]",
        "vendor_spec",
        "text_reported",
        "is_approx",
        "value_num",
        "uncertainty",
        "replicates",
        "observations[]",
        "observation_ids",
        "evidence_quality",
        "supported_limited",
    ):
        assert kw in ext_tpl

    audit_tpl = agent.DEFAULT_AGENT_PROFILES["material_audit"]["default_prompt_template"]
    for kw in (
        "properties[]",
        "vendor_spec",
        "text_reported",
        "observations[]",
        "evidence_quality",
        "supported_limited",
    ):
        assert kw in audit_tpl

    doc = sample_three_layer("Step A+ 导出测试")
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "Al2O3",
            "role": "功能填料",
            "grade": "Nano",
            "amount_text": "10",
            "unit": "wt%",
            "is_variable": True,
            "properties": [{"prop": "D50", "value_text": "50", "unit": "nm", "value_num": 50}],
        }
    ]
    doc["measurements"] = [
        {
            "measurement_id": "m1",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "porosity",
            "value_text": "42",
            "value_num": 42.0,
            "is_approx": True,
            "uncertainty": "1.5",
            "replicates": "n=3",
            "unit": "%",
            "conditions": "",
            "baseline_delta": "",
            "data_origin": "vendor_spec",
            "locator_ids": ["l1"],
        }
    ]
    monkeypatch.setattr(
        db,
        "_confirmed_materials",
        lambda conn, domain_code="", material_type="": [
            {
                "material_id": "MAT-PLUS-1",
                "domain_name": "电池隔膜",
                "domain_names": ["电池隔膜"],
                "material_type": "paper",
                "title": "Step A+ 导出",
                "three_layer_draft": doc,
            }
        ],
    )
    headers, rows = export.build_library_wide_table(None)
    row0 = dict(zip(headers, rows[0], strict=True))
    assert "D50: 50 nm" in row0["配方·功能填料"]
    assert "≈42 %" in row0["孔隙率"]
    assert "(±1.5)" in row0["孔隙率"]
    assert "[n=3]" in row0["孔隙率"]
    assert "[厂商/材料规格]" in row0["孔隙率"]


def test_parse_numeric_value_finite_and_approx_preservation() -> None:
    assert schemas.parse_numeric_value("1e500") == (None, False)
    assert schemas.parse_numeric_value("约 1e500") == (None, True)
    assert schemas.parse_numeric_value("1" + "0" * 400) == (None, False)
    assert schemas.parse_numeric_value("约 10-20") == (None, True)
    assert schemas.parse_numeric_value("~95%") == (None, True)


def test_validate_three_layer_rejects_nonfinite_and_unhashable_ids() -> None:
    doc = sample_three_layer("边界校验测试")
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "Al2O3",
            "role": "功能填料",
            "properties": [
                {"prop": "D50", "value_text": "50", "unit": "nm", "value_num": float("inf")},
            ],
        }
    ]
    doc["study_units"][0]["figure"] = {"locator_id": {"bad": "id"}}
    doc["measurements"] = [
        {
            "measurement_id": "m1",
            "unit_id": "u1",
            "sample_id": ["s1"],
            "metric": "porosity",
            "value_text": "42",
            "value_num": float("nan"),
            "unit": "%",
            "conditions": "",
            "baseline_delta": "",
            "locator_ids": [{"bad": "loc"}],
        }
    ]
    doc["observations"] = [
        {
            "observation_id": "obs1",
            "unit_id": "u1",
            "sample_ids": [{"bad": "sample"}],
            "method": "SEM",
            "summary": "均匀",
            "locator_ids": [["loc1"]],
        }
    ]
    doc["findings"] = [
        {
            "finding_id": "f1",
            "unit_id": "u1",
            "relation_to_l1": "supports",
            "statement": "结论",
            "conditions": "",
            "assessment": "supported",
            "assessment_rationale": "r",
            "measurement_ids": [{"bad": "m"}],
            "observation_ids": [["obs1"]],
            "locator_ids": [{"bad": "l"}],
        }
    ]
    errs = schemas.validate_three_layer(doc)
    assert errs
    assert any("properties[0].value_num" in e for e in errs)
    assert any("measurements[0].value_num" in e for e in errs)
    assert any("figure.locator_id" in e for e in errs)
    assert any("observations[0]" in e for e in errs)
    assert any("findings[0]" in e for e in errs)


def test_observation_only_experimental_finding_inference_and_diagnostics() -> None:
    assert schemas.infer_evidence_basis({"observation_ids": ["obs-1"]}) == "experimental"

    doc_obs_only = sample_three_layer("纯定性表征实验结论")
    doc_obs_only["observations"] = [
        {
            "observation_id": "obs-1",
            "unit_id": "u1",
            "sample_ids": ["s1"],
            "method": "SEM",
            "summary": "涂层均匀无团聚",
            "locator_ids": ["l1"],
        }
    ]
    doc_obs_only["findings"][0]["evidence_basis"] = "experimental"
    doc_obs_only["findings"][0]["measurement_ids"] = []
    doc_obs_only["findings"][0]["observation_ids"] = ["obs-1"]
    assert schemas.validate_three_layer(doc_obs_only) == []
    diag_ok = schemas.diagnose_step_a_quality(doc_obs_only)
    assert not any(
        "未绑定任何 measurement_ids 或 observation_ids" in w for w in diag_ok["warnings"]
    )

    doc_obs_only["findings"][0]["observation_ids"] = []
    diag_warn = schemas.diagnose_step_a_quality(doc_obs_only)
    assert any("未绑定任何 measurement_ids 或 observation_ids" in w for w in diag_warn["warnings"])

    ext_tpl = agent.DEFAULT_AGENT_PROFILES["material_extract"]["default_prompt_template"]
    audit_tpl = agent.DEFAULT_AGENT_PROFILES["material_audit"]["default_prompt_template"]
    assert "observation_ids" in ext_tpl
    assert "observation_ids" in audit_tpl


def test_rd_plan_compact_card_and_prompt_passthrough_step_a_plus(tmp_path: Path) -> None:
    plan_tpl = agent.DEFAULT_AGENT_PROFILES["rd_plan"]["default_prompt_template"]
    for kw in (
        "table_measured",
        "text_reported",
        "vendor_spec",
        "plot_estimated",
        "model_predicted",
        "derived",
        "properties[]",
        "observations[]",
        "evidence_quality",
    ):
        assert kw in plan_tpl

    doc = sample_three_layer("Step A+ 卡片透传")
    doc["test_systems"] = [
        {
            "system_id": "ts-1",
            "name": "Li||LiFePO4 半电池",
            "system_type": "half_cell",
            "cathode": "LFP",
            "anode": "Li",
            "electrolyte": "1M LiPF6 EC/DMC",
            "test_conditions": "25°C, 1C",
            "missing_info": "",
        }
    ]
    doc["study_units"][0]["samples"][0]["ingredients"] = [
        {
            "name": "Al2O3",
            "role": "功能填料",
            "properties": [{"prop": "D50", "value_text": "50", "unit": "nm", "value_num": 50.0}],
        }
    ]
    doc["measurements"] = [
        {
            "measurement_id": "m1",
            "unit_id": "u1",
            "sample_id": "s1",
            "metric": "ionic_conductivity",
            "value_text": "1.2",
            "value_num": 1.2,
            "is_approx": True,
            "uncertainty": "0.1",
            "replicates": "n=3",
            "unit": "mS/cm",
            "conditions": "25°C",
            "baseline_delta": "",
            "data_origin": "text_reported",
            "measurement_object": "composite_separator",
            "measurement_basis": "EIS Nyquist",
            "test_system_id": "ts-1",
            "locator_ids": ["l1"],
        }
    ]
    doc["observations"] = [
        {
            "observation_id": "obs-1",
            "unit_id": "u1",
            "sample_ids": ["s1"],
            "method": "SEM",
            "summary": "孔隙分布均匀",
            "locator_ids": ["l1"],
        }
    ]
    doc["findings"][0]["observation_ids"] = ["obs-1"]
    doc["findings"][0]["evidence_quality"] = {
        "evidence_type": "direct_experimental",
        "control_adequacy": "adequate",
        "repeatability": "n=3",
        "variable_control": "controlled",
        "consistency": "consistent",
        "applicability": "high",
    }

    captured_card: dict = {}

    def _plan_runner(_prompt, _schema, setup_fn, _settings, stage=""):
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        setup_fn(work_dir)
        captured_card.update(
            json.loads((work_dir / "source" / "materials" / "mat-plus-1.json").read_text("utf-8"))
        )
        return {
            "generated_title": "测试方案",
            "hypothesis": "假设",
            "experimental_matrix": [
                {
                    "sample_name": "S1",
                    "role": "实验组",
                    "formulation_or_process": "Al2O3 50nm",
                    "expected_effect": "提升电导率",
                }
            ],
            "test_protocol": "EIS",
            "success_criteria": [
                {"metric": "离子电导率", "target": ">= 1.0", "unit": "mS/cm", "method": "EIS"}
            ],
            "risk_boundaries": "无",
        }, {"stage": stage}

    agent.run_rd_plan_pipeline(
        {"task_id": "MB-RD-PLUS", "domain_code": "separator-coating", "goal_input": "提升电导率"},
        {
            "domain_code": "separator-coating",
            "name": "电池隔膜",
            "description": "隔膜",
            "focus_hints": "电导率",
            "standard_metrics": "离子电导率 (mS/cm)",
            "formulation_slots": "基膜、填料",
        },
        [
            {
                "material_id": "mat-plus-1",
                "title": "Step A+ 素材",
                "material_type": "paper",
                "three_layer_draft": doc,
            }
        ],
        {"agent_profiles": {}},
        runner=_plan_runner,
    )

    assert captured_card["test_systems"][0]["system_id"] == "ts-1"
    assert captured_card["observations"][0]["observation_id"] == "obs-1"
    assert (
        captured_card["study_units"][0]["samples"][0]["ingredients"][0]["properties"][0][
            "value_num"
        ]
        == 50.0
    )
    m0 = captured_card["measurements"][0]
    assert m0["value_num"] == 1.2
    assert m0["is_approx"] is True
    assert m0["uncertainty"] == "0.1"
    assert m0["replicates"] == "n=3"
    assert m0["measurement_object"] == "composite_separator"
    assert m0["measurement_basis"] == "EIS Nyquist"
    assert m0["test_system_id"] == "ts-1"
    f0 = captured_card["findings"][0]
    assert f0["observation_ids"] == ["obs-1"]
    assert f0["evidence_quality"]["evidence_type"] == "direct_experimental"
