"""Tests for orthogonal 3-layer schemas, SSRF guard, and restricted claude CLI sandbox."""

from __future__ import annotations

from pathlib import Path

import pytest

from material_brain import agent, parser, schemas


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
    env = agent.build_child_env("sk-key-1", "https://api.tokenkey.dev", tmp_path)
    assert "HOST_SECRET_XYZ" not in env
    assert env["ANTHROPIC_API_KEY"] == "sk-key-1"
    assert env["ANTHROPIC_BASE_URL"] == "https://api.tokenkey.dev"
