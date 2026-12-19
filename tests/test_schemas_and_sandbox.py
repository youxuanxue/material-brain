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


def test_validate_three_layer_sample_attributes():
    doc = {
        "title": "测试文献",
        "abstract_zh": "摘要",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "q",
                "design": "d",
                "summary": "s",
                "limit_text": "",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "ACS-2",
                        "role": "实验组",
                        "composition": "Al2O3/PLSS 涂覆 PE",
                        "attributes": {"Al2O3与PLSS质量比": "1:2", "粒径": "2-4 nm"},
                    }
                ],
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
    assert schemas.validate_three_layer(doc) == []

    bad_doc = {
        **doc,
        "study_units": [
            {
                **doc["study_units"][0],
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "ACS-2",
                        "role": "实验组",
                        "composition": "Al2O3/PLSS",
                        "attributes": {"ratio": 123},
                    }
                ],
            }
        ],
    }
    assert any("attributes" in e for e in schemas.validate_three_layer(bad_doc))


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

    xlsx_bytes = export.render_xlsx_bytes(["样品", "热收缩率"], [["ACS-1", "6.1 %"]])
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert "xl/worksheets/sheet1.xml" in zf.namelist()
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "ACS-1" in sheet_xml
        assert "6.1 %" in sheet_xml
