"""Unit tests for agy_cli (Gemini) and codex_cli (GPT) sandboxed runners and auto CLI pairing."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from material_brain import agent, cli_runners, openai_runtime, schemas


def test_agy_cli_command_settings_env_and_parse(tmp_path: Path, monkeypatch):
    work_dir = tmp_path / "ws"
    work_dir.mkdir()
    agy_home = tmp_path / ".agy-home"
    agy_home.mkdir()
    schema_path = tmp_path / "schema.json"
    settings_path = tmp_path / "settings.json"

    assert cli_runners.normalize_gemini_base_url("https://tk.example.com/v1/") == (
        "https://tk.example.com"
    )
    assert cli_runners.normalize_gemini_base_url("https://tk.example.com/v1beta") == (
        "https://tk.example.com"
    )
    assert cli_runners.normalize_gemini_base_url("https://tk.example.com/proxy/v1beta/") == (
        "https://tk.example.com/proxy"
    )

    settings_obj = cli_runners.build_agy_settings(
        "https://tk.example.com/v1beta/", "models/gemini-4-neon", work_dir
    )
    assert settings_obj["modelProvider"] == "gemini"
    assert settings_obj["agentMode"] == ""
    assert settings_obj["toolPermission"] == "request-review"
    assert settings_obj["allowNonWorkspaceAccess"] is False
    assert settings_obj["disableSlashCommands"] is True
    assert settings_obj["sharedServer"] == "off"
    assert settings_obj["customModelsConfig"]["customModels"] == {
        "gemini-4-neon": {
            "modelName": "gemini-api://models/gemini-4-neon",
            "label": "gemini-4-neon",
        }
    }
    assert settings_obj["permissions"]["allow"] == [f"read_file({work_dir.resolve()})"]
    for denied in (
        "write_file(*)",
        "command(*)",
        "read_url(*)",
        "execute_url(*)",
        "download_url(*)",
        "mcp(*)",
    ):
        assert denied in settings_obj["permissions"]["deny"]

    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    env = cli_runners.build_agy_env(
        "sk-gem-secret", "https://tk.example.com/v1/", agy_home, proxy_url=""
    )
    assert env["HOME"] == str(agy_home)
    assert env["XDG_CONFIG_HOME"] == str(agy_home / ".config")
    assert env["XDG_DATA_HOME"] == str(agy_home / ".local" / "share")
    assert env["XDG_STATE_HOME"] == str(agy_home / ".local" / "state")
    assert env["GEMINI_API_KEY"] == "sk-gem-secret"
    assert env["GOOGLE_GEMINI_BASE_URL"] == "https://tk.example.com"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert "HTTP_PROXY" not in env  # socks* filtered
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:8080"

    cmd = cli_runners.build_agy_command(
        "/opt/homebrew/bin/agy",
        "models/gemini-helium",
        "extract paper",
        schema_path,
        settings_path,
        timeout=300,
        effort="low",
    )
    assert cmd[:5] == ["/opt/homebrew/bin/agy", "--no-server", "--sandbox", "-p", "extract paper"]
    assert cmd[cmd.index("--model") + 1] == "gemini-helium"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--json-schema") + 1] == str(schema_path)
    assert cmd[cmd.index("--print-timeout") + 1] == "300s"
    assert "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--settings") + 1] == str(settings_path)
    assert cmd[cmd.index("--effort") + 1] == "low"

    cmd_default = cli_runners.build_agy_command(
        "/opt/homebrew/bin/agy",
        "models/gemini-4-neon",
        "extract paper",
        schema_path,
        settings_path,
        timeout=300,
        effort="",
    )
    assert cmd_default[cmd_default.index("--effort") : cmd_default.index("--effort") + 2] == [
        "--effort",
        "medium",
    ]

    cmd_high = cli_runners.build_agy_command(
        "/opt/homebrew/bin/agy",
        "models/gemini-4-neon",
        "extract paper",
        schema_path,
        settings_path,
        timeout=300,
        effort="high",
    )
    assert cmd_high[cmd_high.index("--effort") : cmd_high.index("--effort") + 2] == [
        "--effort",
        "high",
    ]

    # Success envelope parsing + cache_read_tokens normalization
    ok_payload = json.dumps(
        {
            "conversation_id": "conv-1",
            "status": "SUCCESS",
            "response": '{"ok": true}',
            "structured_output": {"ok": True},
            "num_turns": 2,
            "usage": {
                "input_tokens": 1200,
                "output_tokens": 350,
                "thinking_tokens": 120,
                "cache_read_tokens": 800,
                "total_tokens": 1550,
            },
        }
    ).encode("utf-8")
    env_out, structured = cli_runners.parse_agy_output(ok_payload, b"", 0)
    assert structured == {"ok": True}
    assert env_out["_protocol"] == "agy_cli"
    assert env_out["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 350,
        "thinking_tokens": 120,
        "cache_read_input_tokens": 800,
    }

    # status=ERROR preserves usage in failed_provenance and redacts API key
    err_payload = json.dumps(
        {
            "status": "ERROR",
            "error": "quota exceeded for sk-gem-secret",
            "usage": {"input_tokens": 500, "output_tokens": 10},
        }
    ).encode("utf-8")
    with pytest.raises(agent.AgentExecutionError, match="quota exceeded") as exc_info:
        cli_runners.parse_agy_output(err_payload, b"", 1, api_key="sk-gem-secret")
    assert exc_info.value.code == "AGENT_FAILED"
    assert "sk-gem-secret" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert exc_info.value.failed_provenance == {
        "usage": {"input_tokens": 500, "output_tokens": 10},
        "total_cost_usd": None,
    }


def test_codex_cli_command_config_strict_schema_and_parse(tmp_path: Path, monkeypatch):
    work_dir = tmp_path / "ws"
    work_dir.mkdir()
    codex_home = tmp_path / ".codex-home"
    codex_home.mkdir()
    schema_path = tmp_path / "schema.json"
    output_path = tmp_path / "last.json"

    toml_text = cli_runners.render_codex_config_toml(
        "https://tk.example.com/", "gpt-6.3-astra", effort="medium"
    )
    assert 'model_provider = "mb_gateway"' in toml_text
    assert 'model = "gpt-6.3-astra"' in toml_text
    assert 'approval_policy = "never"' in toml_text
    assert 'model_reasoning_effort = "medium"' in toml_text
    assert 'base_url = "https://tk.example.com/v1"' in toml_text
    assert 'env_key = "OPENAI_API_KEY"' in toml_text
    assert 'wire_api = "responses"' in toml_text
    assert cli_runners.normalize_openai_v1_base_url("https://tk.example.com/v1/") == (
        "https://tk.example.com/v1"
    )

    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "socks5h://127.0.0.1:1080")
    env = cli_runners.build_codex_env(
        "sk-codex-secret", codex_home, proxy_url="http://127.0.0.1:7890"
    )
    assert env["OPENAI_API_KEY"] == "sk-codex-secret"
    assert env["CODEX_HOME"] == str(codex_home)
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"

    cmd = cli_runners.build_codex_command(
        "/opt/homebrew/bin/codex", "gpt-6.3-astra", work_dir, schema_path, output_path
    )
    assert cmd[:2] == ["/opt/homebrew/bin/codex", "exec"]
    assert cmd[cmd.index("-m") + 1] == "gpt-6.3-astra"
    assert cmd[cmd.index("-s") + 1] == "read-only"
    assert "--ephemeral" in cmd
    assert "--skip-git-repo-check" in cmd
    assert "--ignore-rules" in cmd
    assert "--ignore-user-config" not in cmd  # must read isolated $CODEX_HOME/config.toml
    assert cmd[cmd.index("--output-schema") + 1] == str(schema_path)
    assert "--json" in cmd
    assert cmd[cmd.index("-o") + 1] == str(output_path)
    assert cmd[-1] == "-"

    # Strict schema adaptation across ALL 7 MB schemas
    def _assert_strict(node):
        if isinstance(node, dict):
            # OpenAI strict mode forbids minLength/maxLength
            assert "minLength" not in node
            assert "maxLength" not in node
            # Never emit multi-type nullable alongside type-specific constraints
            t = node.get("type")
            if isinstance(t, list) and "null" in t:
                assert "properties" not in node
                assert "items" not in node
                if "enum" in node:
                    assert None in node["enum"]
            if "properties" in node:
                assert node.get("additionalProperties") is False
                assert set(node.get("required") or []) == set(node["properties"].keys())
                for v in node["properties"].values():
                    _assert_strict(v)
            if "items" in node:
                _assert_strict(node["items"])
            for bkey in ("anyOf", "oneOf", "allOf"):
                for b in node.get(bkey) or []:
                    _assert_strict(b)

    for schema_name in (
        "THREE_LAYER_SCHEMA",
        "FAST_REPAIR_PATCH_SCHEMA",
        "CHART_EXTRACT_PATCH_SCHEMA",
        "INSIGHT_SYNTH_PATCH_SCHEMA",
        "AUDIT_REPORT_SCHEMA",
        "RD_PLAN_SCHEMA",
        "RD_FEEDBACK_EVAL_SCHEMA",
    ):
        strict_s = cli_runners.to_openai_strict_schema(getattr(schemas, schema_name))
        _assert_strict(strict_s)

    strict = cli_runners.to_openai_strict_schema(schemas.THREE_LAYER_SCHEMA)
    assert "anyOf" in strict["properties"]["source_meta"]
    assert {"type": "null"} in strict["properties"]["source_meta"]["anyOf"]
    assert "anyOf" in strict["properties"]["study_units"]["items"]["properties"]["figure"]
    meas_props = strict["properties"]["measurements"]["items"]["properties"]
    assert "anyOf" in meas_props["data_origin"]
    assert {"type": "null"} in meas_props["data_origin"]["anyOf"]

    # strip_optional_nulls drops strict-injected optional nulls while keeping explicitly nullable source_meta/value_num/figure
    sample_out = {
        "title": "Test Paper",
        "abstract_zh": "摘要",
        "source_meta": None,  # explicitly nullable in THREE_LAYER_SCHEMA -> preserved
        "test_systems": None,  # optional -> stripped
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "q",
                "design": "d",
                "summary": "s",
                "limit_text": "",
                "confounders": None,  # optional -> stripped
                "missing_params": None,
                "evidence_profile": None,
                "figure": None,  # explicitly nullable in THREE_LAYER_SCHEMA -> preserved!
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "Bare PE",
                        "role": "对照组",
                        "composition": "PE",
                        "process_route": None,
                        "material_family": None,
                        "sample_type": None,
                        "modification_tags": None,
                        "ingredients": None,
                        "process_params": None,
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "孔隙率",
                "value_text": "42",
                "value_num": None,  # explicitly nullable -> preserved!
                "unit": "%",
                "conditions": "25°C",
                "baseline_delta": "",
                "data_origin": None,
                "locator_ids": ["l1"],
            }
        ],
        "observations": None,
        "findings": [],
        "locators": [
            {
                "locator_id": "l1",
                "page": 1,
                "section": "Table 1",
                "quote": "Porosity 42%",
                "evidence_role": "supports",
            }
        ],
    }
    output_path.write_text(json.dumps(sample_out, ensure_ascii=False), encoding="utf-8")
    jsonl_stdout = (
        json.dumps({"type": "thread.started", "thread_id": "t1"})
        + "\n"
        + json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 24000,
                    "cached_input_tokens": 20000,
                    "output_tokens": 600,
                },
            }
        )
        + "\n"
    ).encode("utf-8")
    env_out, cleaned = cli_runners.parse_codex_output(
        jsonl_stdout, b"", output_path, 0, schemas.THREE_LAYER_SCHEMA
    )
    assert env_out["_protocol"] == "codex_cli"
    assert env_out["usage"] == {
        "input_tokens": 24000,
        "output_tokens": 600,
        "cache_read_input_tokens": 20000,
    }
    assert cleaned["source_meta"] is None  # explicitly nullable in THREE_LAYER_SCHEMA
    assert "test_systems" not in cleaned
    assert cleaned["study_units"][0]["figure"] is None
    assert "confounders" not in cleaned["study_units"][0]
    assert cleaned["measurements"][0]["value_num"] is None
    assert "data_origin" not in cleaned["measurements"][0]
    assert schemas.validate_three_layer(cleaned) == []

    # Populated source_meta + test_systems strips optional nulls (cathode/anode) and passes validate_three_layer
    populated = cli_runners.strip_optional_nulls(
        {
            **sample_out,
            "source_meta": {
                "original_title": "Paper Title",
                "doi": "10.1000/test",
                "year": "2026",
                "venue": "J. Power Sources",
            },
            "test_systems": [
                {
                    "system_id": "ts1",
                    "name": "Half cell",
                    "system_type": "half_cell",
                    "cathode": None,
                    "anode": None,
                    "electrolyte": None,
                    "test_conditions": None,
                    "missing_info": None,
                }
            ],
        },
        schemas.THREE_LAYER_SCHEMA,
    )
    assert populated["source_meta"]["original_title"] == "Paper Title"
    assert populated["test_systems"] == [
        {"system_id": "ts1", "name": "Half cell", "system_type": "half_cell"}
    ]
    assert "observations" not in populated
    assert schemas.validate_three_layer(populated) == []

    # parse_codex_output redacts api_key on error
    with pytest.raises(agent.AgentExecutionError) as codex_err:
        cli_runners.parse_codex_output(
            b"",
            b"upstream rejected key sk-codex-secret",
            output_path,
            1,
            schemas.THREE_LAYER_SCHEMA,
            api_key="sk-codex-secret",
        )
    assert "sk-codex-secret" not in str(codex_err.value)
    assert "[REDACTED]" in str(codex_err.value)


def test_auto_routing_end_to_end_cli_dispatch_and_missing_cli_failover(monkeypatch):
    seen: list[dict] = []

    def _fake_which(name: str) -> str | None:
        return {
            "agy": "/opt/homebrew/bin/agy",
            "codex": "/opt/homebrew/bin/codex",
            "claude": "/usr/local/bin/claude",
        }.get(name)

    def _fake_popen(cmd, **kwargs):
        seen.append({"cmd": list(cmd), "env": dict(kwargs["env"])})
        stdout_f = kwargs["stdout"]
        exe = cmd[0]
        if exe.endswith("agy"):
            settings_path = Path(cmd[cmd.index("--settings") + 1])
            settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
            assert settings_data["modelProvider"] == "gemini"
            assert "command(*)" in settings_data["permissions"]["deny"]
            assert kwargs["env"]["HOME"] != os.environ.get("HOME")
            payload = {
                "status": "SUCCESS",
                "structured_output": {"via": "agy"},
                "usage": {
                    "input_tokens": 111,
                    "output_tokens": 22,
                    "thinking_tokens": 15,
                    "cache_read_tokens": 33,
                },
            }
            stdout_f.write(json.dumps(payload).encode("utf-8"))
            stdout_f.flush()
        elif exe.endswith("codex"):
            codex_home = Path(kwargs["env"]["CODEX_HOME"])
            assert (codex_home / "config.toml").is_file()
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.write_text(json.dumps({"via": "codex"}), encoding="utf-8")
            stdout_f.write(
                (
                    json.dumps(
                        {
                            "type": "turn.completed",
                            "usage": {
                                "input_tokens": 200,
                                "cached_input_tokens": 50,
                                "output_tokens": 40,
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            stdout_f.flush()
        else:
            payload = {
                "is_error": False,
                "subtype": "success",
                "structured_output": {"via": "claude"},
                "usage": {"input_tokens": 300, "output_tokens": 60},
            }
            stdout_f.write(json.dumps(payload).encode("utf-8"))
            stdout_f.flush()
        return SimpleNamespace(pid=42424, returncode=0, poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(agent.shutil, "which", _fake_which)
    monkeypatch.setattr(agent.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(agent, "_stop_process", lambda *_a, **_kw: None)

    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["via"],
        "properties": {"via": {"type": "string"}},
    }
    for model, expected_via, expected_proto, expected_agent in (
        ("gemini-4-neon", "agy", "agy_cli", "agy"),
        ("gpt-6.3-astra", "codex", "codex_cli", "codex"),
        ("claude-sonnet-4-6", "claude", "anthropic_cli", "claude"),
    ):
        out, prov = agent.invoke_claude_sandbox(
            "demo",
            schema,
            lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
            {
                "max_attempts": 1,
                "endpoints": [
                    {
                        "endpoint_id": f"ep-{expected_agent}",
                        "name": expected_agent,
                        "provider_base_url": "https://tk.example.com",
                        "api_key": "sk-key",
                        "model": model,
                        "protocol": "auto",
                        "enabled": True,
                    }
                ],
            },
            sleep_fn=lambda _s: None,
        )
        assert out == {"via": expected_via}
        assert prov["protocol"] == expected_proto
        assert prov["agent"] == expected_agent
        if expected_agent == "agy":
            assert prov["usage"] == {
                "input_tokens": 111,
                "output_tokens": 22,
                "thinking_tokens": 15,
                "cache_read_input_tokens": 33,
            }
        elif expected_agent == "codex":
            assert prov["usage"] == {
                "input_tokens": 200,
                "output_tokens": 40,
                "cache_read_input_tokens": 50,
            }
        else:
            assert prov["usage"] == {"input_tokens": 300, "output_tokens": 60}

    # Strict pairing: missing agy CLI raises AGENT_CLI_MISSING and fails over to backup endpoint
    monkeypatch.setattr(
        agent.shutil,
        "which",
        lambda name: "/opt/homebrew/bin/codex" if name == "codex" else None,
    )
    out_fb, prov_fb = agent.invoke_claude_sandbox(
        "demo failover",
        schema,
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        {
            "max_attempts": 2,
            "endpoints": [
                {
                    "endpoint_id": "ep-gem",
                    "name": "Gemini",
                    "provider_base_url": "https://tk.example.com",
                    "api_key": "sk-key",
                    "model": "gemini-helium",
                    "protocol": "auto",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-gpt",
                    "name": "GPT",
                    "provider_base_url": "https://tk.example.com",
                    "api_key": "sk-key",
                    "model": "gpt-6.3-astra",
                    "protocol": "auto",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out_fb == {"via": "codex"}
    assert prov_fb["protocol"] == "codex_cli"
    assert prov_fb["attempt_trace"][0]["error_code"] == "AGENT_CLI_MISSING"
    assert prov_fb["attempt_trace"][0]["protocol"] == "agy_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "deepseek-chat") == "openai_responses"


def test_agy_large_prompt_spill_and_claude_cli_secret_redaction(monkeypatch):
    # 1) agy_cli spills >64KB prompt to read-only source/_task_prompt.md to avoid ARG_MAX
    spilled_prompt: list[str] = []

    def _fake_agy_popen(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        prompt_file = cwd / "source" / "_task_prompt.md"
        assert prompt_file.is_file()
        assert len(prompt_file.read_text(encoding="utf-8")) > 65536
        spilled_prompt.append(cmd[cmd.index("-p") + 1])
        stdout_f = kwargs["stdout"]
        stdout_f.write(
            json.dumps(
                {
                    "status": "SUCCESS",
                    "structured_output": {"ok": True},
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            ).encode("utf-8")
        )
        stdout_f.flush()
        return SimpleNamespace(pid=42425, returncode=0, poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(agent.subprocess, "Popen", _fake_agy_popen)
    monkeypatch.setattr(agent, "_stop_process", lambda *_a, **_kw: None)

    huge_prompt = "材料科学论文全文内容" * 10000
    out, _prov = agent.invoke_claude_sandbox(
        huge_prompt,
        {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        {
            "max_attempts": 1,
            "endpoints": [
                {
                    "endpoint_id": "ep-agy",
                    "name": "AGY",
                    "provider_base_url": "https://tk.example.com",
                    "api_key": "sk-agy-secret",
                    "model": "gemini-4-neon",
                    "protocol": "agy_cli",
                    "enabled": True,
                }
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out == {"ok": True}
    assert spilled_prompt and "source/_task_prompt.md" in spilled_prompt[0]

    # 2) anthropic_cli redacts api_key on non-zero exit error
    def _fake_claude_fail(cmd, **kwargs):
        stderr_f = kwargs["stderr"]
        stderr_f.write(b"auth rejected for key sk-claude-secret-999")
        stderr_f.flush()
        return SimpleNamespace(pid=42426, returncode=1, poll=lambda: 1, wait=lambda: 1)

    monkeypatch.setattr(agent.subprocess, "Popen", _fake_claude_fail)
    with pytest.raises(agent.AgentExecutionError) as exc_info:
        agent.invoke_claude_sandbox(
            "demo",
            {"type": "object"},
            lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
            {
                "max_attempts": 1,
                "endpoints": [
                    {
                        "endpoint_id": "ep-cl",
                        "name": "Claude",
                        "provider_base_url": "https://tk.example.com",
                        "api_key": "sk-claude-secret-999",
                        "model": "claude-sonnet-4-6",
                        "protocol": "anthropic_cli",
                        "enabled": True,
                    }
                ],
            },
            sleep_fn=lambda _s: None,
        )
    assert "sk-claude-secret-999" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
