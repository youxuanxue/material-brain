"""Unit tests for OpenAI native multi-protocol runtime, sandbox guards, and heterogeneous failover."""

from __future__ import annotations

import base64
import io
import json
import re
import ssl
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from material_brain import agent, db, openai_runtime, schemas, web

# Minimal valid 1x1 PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _FakeHTTPResponse:
    def __init__(
        self, payload: dict | bytes, status: int = 200, headers: dict[str, str] | None = None
    ):
        self.status = status
        self.headers = dict(headers or {})
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self._stream = io.BytesIO(self._raw)

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def readline(self, n: int = -1) -> bytes:
        return self._stream.readline(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _ScriptedOpener:
    def __init__(self, responses: list):
        self._responses = list(responses)
        self.requests: list[dict] = []

    def open(self, req, timeout=None):
        body_bytes = req.data or b""
        self.requests.append(
            {
                "url": req.full_url,
                "headers": dict(req.header_items()),
                "body": json.loads(body_bytes.decode("utf-8")) if body_bytes else None,
                "timeout": timeout,
            }
        )
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _make_http_error(
    code: int, body: dict | str, url: str = "https://api.example.com/v1/responses"
):
    raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs={}, fp=io.BytesIO(raw))


def test_protocol_normalization_and_auto_routing():
    assert openai_runtime.normalize_protocol(None) == "auto"
    assert openai_runtime.normalize_protocol("") == "auto"
    assert openai_runtime.normalize_protocol("  OPENAI_RESPONSES ") == "openai_responses"
    assert openai_runtime.normalize_protocol("  GEMINI_V1BETA ") == "gemini_v1beta"
    assert openai_runtime.normalize_protocol("  AGY_CLI ") == "agy_cli"
    assert openai_runtime.normalize_protocol("  CODEX_CLI ") == "codex_cli"

    with pytest.raises(ValueError, match="不支持的请求协议"):
        openai_runtime.normalize_protocol("gemini_native")

    # Auto routing: claude* -> anthropic_cli; gemini* -> agy_cli; gpt*/o1/o3/o4/codex* -> codex_cli; others -> openai_responses
    assert openai_runtime.resolve_endpoint_protocol("auto", "claude-sonnet-4-6") == "anthropic_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "Claude-Opus-4") == "anthropic_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "gemini-4-neon") == "agy_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "Gemini-3-Pro") == "agy_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "models/gemini-4-neon") == "agy_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "gpt-6.3-astra") == "codex_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "gpt-5.4") == "codex_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "o3-mini") == "codex_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "codex-mini-latest") == "codex_cli"
    assert openai_runtime.resolve_endpoint_protocol("auto", "deepseek-chat") == "openai_responses"

    # Explicit protocols override auto
    assert (
        openai_runtime.resolve_endpoint_protocol("openai_chat", "claude-sonnet-4-6")
        == "openai_chat"
    )
    assert (
        openai_runtime.resolve_endpoint_protocol("gemini_v1beta", "gpt-6.3-astra")
        == "gemini_v1beta"
    )
    assert (
        openai_runtime.resolve_endpoint_protocol("anthropic_cli", "gpt-6.3-astra")
        == "anthropic_cli"
    )
    assert openai_runtime.resolve_endpoint_protocol("agy_cli", "gpt-6.3-astra") == "agy_cli"
    assert openai_runtime.resolve_endpoint_protocol("codex_cli", "gemini-4-neon") == "codex_cli"
    assert (
        openai_runtime.resolve_endpoint_protocol("openai_responses", "claude-opus")
        == "openai_responses"
    )

    assert (
        openai_runtime._resolve_api_url("https://api.tokenkey.dev", "openai_responses")
        == "https://api.tokenkey.dev/v1/responses"
    )
    assert (
        openai_runtime._resolve_api_url("https://api.tokenkey.dev/v1", "openai_responses")
        == "https://api.tokenkey.dev/v1/responses"
    )
    assert (
        openai_runtime._resolve_api_url("https://api.tokenkey.dev", "openai_chat")
        == "https://api.tokenkey.dev/v1/chat/completions"
    )
    assert (
        openai_runtime._resolve_api_url(
            "https://gemini.example.com", "gemini_v1beta", model="gemini-4-neon"
        )
        == "https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )
    assert (
        openai_runtime._resolve_api_url(
            "https://gemini.example.com/v1", "gemini_v1beta", model="gemini-4-neon"
        )
        == "https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )
    assert (
        openai_runtime._resolve_api_url(
            "https://gemini.example.com/v1beta", "gemini_v1beta", model="models/gemini-4-neon"
        )
        == "https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )


def test_sandbox_tools_readonly_and_path_escape_blocked(tmp_path: Path):
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("DIR_SECRET_LEAK", encoding="utf-8")

    work_dir = tmp_path / "sandbox"
    src = work_dir / "source"
    src.mkdir(parents=True)
    (src / "fulltext.md").write_text("Line 1: Bare PE 45%\nLine 2: Al2O3-PE 5%\n", encoding="utf-8")
    (src / "img.png").write_bytes(_TINY_PNG)
    (src / "escape_file.txt").symlink_to(outside)
    (src / "escape_dir").symlink_to(outside_dir)

    # Path traversal & absolute path & null byte & symlink escapes must be blocked
    for bad_path in (
        "../outside_secret.txt",
        "source/../../outside_secret.txt",
        str(outside),
        "/etc/passwd",
        "source/escape_file.txt",
        "source/escape_dir/leak.txt",
        "source/fulltext.md\x00.txt",
        "",
    ):
        with pytest.raises(PermissionError):
            openai_runtime._resolve_sandbox_path(work_dir, bad_path)
        res, img = openai_runtime.execute_sandbox_tool(
            work_dir, ("Read", "Grep", "Glob"), "Read", {"file_path": bad_path}
        )
        assert res.startswith("Error:")
        assert img is None
        assert "TOP_SECRET_OUTSIDE" not in res
        assert "DIR_SECRET_LEAK" not in res

    # Grep must never follow escaping symlinks or accept '..' path
    grep_res, _ = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read", "Grep", "Glob"), "Grep", {"pattern": "SECRET"}
    )
    assert "TOP_SECRET_OUTSIDE" not in grep_res
    assert "DIR_SECRET_LEAK" not in grep_res
    grep_bad, _ = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read", "Grep", "Glob"), "Grep", {"pattern": "SECRET", "path": ".."}
    )
    assert grep_bad.startswith("Error:")

    # Glob must reject '..' and absolute patterns and exclude escaping symlinks
    glob_bad, _ = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read", "Grep", "Glob"), "Glob", {"pattern": "../*"}
    )
    assert glob_bad.startswith("Error:")
    glob_ok, _ = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read", "Grep", "Glob"), "Glob", {"pattern": "source/**/*"}
    )
    assert "source/fulltext.md" in glob_ok
    assert "source/img.png" in glob_ok
    assert "escape_file.txt" not in glob_ok
    assert "leak.txt" not in glob_ok

    # Disallowed write/exec tools are strictly rejected
    for forbidden in ("Bash", "Write", "Edit"):
        out, _ = openai_runtime.execute_sandbox_tool(
            work_dir, ("Read", "Grep", "Glob"), forbidden, {"command": "rm -rf /"}
        )
        assert "禁止调用未授权工具" in out

    # Valid text read with offset/limit + valid PNG read
    txt, img = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read",), "Read", {"file_path": "source/fulltext.md", "offset": 2, "limit": 1}
    )
    assert img is None
    assert "2\tLine 2: Al2O3-PE 5%" in txt
    assert "Line 1" not in txt

    img_msg, img_pair = openai_runtime.execute_sandbox_tool(
        work_dir, ("Read",), "Read", {"file_path": "source/img.png"}
    )
    assert "image/png" in img_msg
    assert img_pair is not None
    assert img_pair[0] == "source/img.png"
    assert img_pair[1].startswith("data:image/png;base64,")


def test_openai_responses_tool_loop_with_png_and_usage():
    final_json = {
        "precision_rate": 0.96,
        "recall_rate": 0.92,
        "summary": "图表读数与正文一致",
        "flagged_items": [],
        "missed_candidates": [],
    }
    opener = _ScriptedOpener(
        [
            # Turn 1: parallel Glob + Read(text) + Read(png)
            _FakeHTTPResponse(
                {
                    "id": "resp_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_glob",
                            "name": "Glob",
                            "arguments": json.dumps({"pattern": "source/**/*"}),
                        },
                        {
                            "type": "function_call",
                            "call_id": "call_txt",
                            "name": "Read",
                            "arguments": json.dumps({"file_path": "source/fulltext.md"}),
                        },
                        {
                            "type": "function_call",
                            "call_id": "call_png",
                            "name": "Read",
                            "arguments": json.dumps(
                                {"file_path": "source/page_images/page-001.png"}
                            ),
                        },
                    ],
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 60,
                        "input_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 50},
                    },
                }
            ),
            # Turn 2: final structured JSON
            _FakeHTTPResponse(
                {
                    "id": "resp_2",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": json.dumps(final_json)}],
                        }
                    ],
                    "usage": {
                        "input_tokens": 1800,
                        "output_tokens": 140,
                        "input_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 0},
                    },
                }
            ),
        ]
    )

    def _setup(work_dir: Path) -> None:
        (work_dir / "source" / "page_images").mkdir(parents=True)
        (work_dir / "source" / "fulltext.md").write_text(
            "## Page 1\nShrinkage 5%\n", encoding="utf-8"
        )
        (work_dir / "source" / "page_images" / "page-001.png").write_bytes(_TINY_PNG)

    env, output, prompt, exec_id, started_at, duration_ms = (
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "请读取沙箱并核对",
            schemas.AUDIT_REPORT_SCHEMA,
            _setup,
            protocol="openai_responses",
            model="gpt-6.3-astra",
            endpoint="https://api.tokenkey.dev",
            api_key="sk-secret-responses",
            proxy_url="http://127.0.0.1:7890",
            timeout=60,
            budget=2.0,
            tools=["Read", "Grep", "Glob"],
            effort="medium",
            system_prompt="严禁猜测数值",
            opener_factory=lambda _p: opener,
        )
    )

    assert output == final_json
    assert env["_protocol"] == "openai_responses"
    assert env["_page_image_count"] == 1
    assert env["turns"] == 2
    assert env["usage"] == {
        "input_tokens": 3000,
        "output_tokens": 200,
        "cache_read_input_tokens": 1400,
        "cache_creation_input_tokens": 50,
    }
    assert len(opener.requests) == 2

    req1 = opener.requests[0]
    assert req1["url"] == "https://api.tokenkey.dev/v1/responses"
    assert req1["headers"]["Authorization"] == "Bearer sk-secret-responses"
    assert req1["body"]["reasoning"] == {"effort": "medium"}
    assert req1["body"]["text"]["format"]["type"] == "json_schema"
    assert req1["body"]["text"]["format"]["strict"] is False
    assert "严禁猜测数值" in req1["body"]["instructions"]
    assert [t["name"] for t in req1["body"]["tools"]] == ["Read", "Grep", "Glob"]

    # Turn 2 input must contain all 3 function_call_output items BEFORE the user input_image item
    req2_input = opener.requests[1]["body"]["input"]
    fc_out_indices = [
        i for i, item in enumerate(req2_input) if item.get("type") == "function_call_output"
    ]
    assert len(fc_out_indices) == 3
    img_msg = req2_input[-1]
    assert img_msg["role"] == "user"
    assert fc_out_indices[-1] < len(req2_input) - 1
    assert any(
        part.get("type") == "input_image"
        and part.get("image_url", "").startswith("data:image/png;base64,")
        for part in img_msg["content"]
    )


def test_openai_chat_tool_loop_with_grep_png_and_usage():
    final_json = {
        "precision_rate": 0.98,
        "recall_rate": 0.95,
        "summary": "Chat 协议核验通过",
        "flagged_items": [],
        "missed_candidates": [],
    }
    opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "id": "chatcmpl_1",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc_grep",
                                        "type": "function",
                                        "function": {
                                            "name": "Grep",
                                            "arguments": json.dumps({"pattern": "Al2O3"}),
                                        },
                                    },
                                    {
                                        "id": "tc_img",
                                        "type": "function",
                                        "function": {
                                            "name": "Read",
                                            "arguments": json.dumps(
                                                {"file_path": "source/fig.jpg"}
                                            ),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 40,
                        "prompt_tokens_details": {"cached_tokens": 100},
                    },
                }
            ),
            _FakeHTTPResponse(
                {
                    "id": "chatcmpl_2",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(final_json),
                            }
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 700,
                        "completion_tokens": 80,
                        "prompt_tokens_details": {"cached_tokens": 250},
                    },
                }
            ),
        ]
    )

    def _setup(work_dir: Path) -> None:
        (work_dir / "source").mkdir(parents=True)
        (work_dir / "source" / "fulltext.md").write_text(
            "PE-Al2O3 shrinkage 5%\n", encoding="utf-8"
        )
        (work_dir / "source" / "fig.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    env, output, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "核验数据",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="openai_chat",
        model="gpt-6.3-astra",
        endpoint="https://api.tokenkey.dev",
        api_key="sk-secret-chat",
        proxy_url="",
        timeout=60,
        budget=2.0,
        tools=["Read", "Grep"],
        effort="high",
        system_prompt="",
        opener_factory=lambda _p: opener,
    )

    assert output == final_json
    assert env["_protocol"] == "openai_chat"
    assert env["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 120,
        "cache_read_input_tokens": 350,
    }
    req1 = opener.requests[0]
    assert req1["url"] == "https://api.tokenkey.dev/v1/chat/completions"
    assert req1["body"]["response_format"]["type"] == "json_schema"
    assert req1["body"]["response_format"]["json_schema"]["strict"] is False
    assert req1["body"]["reasoning_effort"] == "high"

    req2_msgs = opener.requests[1]["body"]["messages"]
    tool_msgs = [m for m in req2_msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert "PE-Al2O3 shrinkage 5%" in tool_msgs[0]["content"]
    img_user_msg = req2_msgs[-1]
    assert img_user_msg["role"] == "user"
    assert any(
        p.get("type") == "image_url"
        and p.get("image_url", {}).get("url", "").startswith("data:image/jpeg;base64,")
        for p in img_user_msg["content"]
    )


def test_openai_runtime_guardrails_proxy_filter_and_secret_redaction(monkeypatch):
    # 1. Proxy builder filters out socks5 env vars when proxy_url is empty
    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1171")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    opener = openai_runtime._build_proxy_opener("")
    proxy_handler = next(h for h in opener.handlers if hasattr(h, "proxies"))
    assert "https" not in proxy_handler.proxies
    assert proxy_handler.proxies["http"] == "http://127.0.0.1:7890"

    opener_explicit = openai_runtime._build_proxy_opener("http://127.0.0.1:9999")
    proxy_handler_ex = next(h for h in opener_explicit.handlers if hasattr(h, "proxies"))
    assert proxy_handler_ex.proxies == {
        "http": "http://127.0.0.1:9999",
        "https": "http://127.0.0.1:9999",
    }

    # 2. Secret redaction in HTTP error detail
    secret = "sk-super-secret-do-not-leak"
    err_opener = _ScriptedOpener(
        [
            _make_http_error(
                401, {"error": {"code": "invalid_api_key", "message": f"bad key {secret}"}}
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as exc_info:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "hi",
            {"type": "object"},
            lambda _wd: None,
            protocol="openai_responses",
            model="gpt-6.3-astra",
            endpoint="https://api.tokenkey.dev",
            api_key=secret,
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=[],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: err_opener,
        )
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert agent._is_hard_failover_error(exc_info.value) is True

    # 3. Max turns guard records accumulated usage in failed_provenance
    loop_resp = _FakeHTTPResponse(
        {
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "Glob",
                    "arguments": json.dumps({"pattern": "*"}),
                }
            ],
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }
    )
    loop_opener = _ScriptedOpener([loop_resp, _FakeHTTPResponse(json.loads(loop_resp._raw))])
    with pytest.raises(agent.AgentExecutionError) as max_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "loop",
            {"type": "object"},
            lambda _wd: None,
            protocol="openai_responses",
            model="gpt-6.3-astra",
            endpoint="https://api.tokenkey.dev",
            api_key="sk-x",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Glob"],
            effort="",
            system_prompt="",
            max_turns=2,
            opener_factory=lambda _p: loop_opener,
        )
    assert max_exc.value.code == "AGENT_MAX_TURNS"
    assert max_exc.value.failed_provenance["usage"]["input_tokens"] == 200

    # 4. Transient SSL EOF retries automatically within _post_json
    monkeypatch.setattr(openai_runtime.time, "sleep", lambda _s: None)
    retry_opener = _ScriptedOpener(
        [
            urllib.error.URLError(ssl.SSLEOFError("EOF occurred in violation of protocol")),
            _FakeHTTPResponse(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": '{"ok":true}'}],
                        }
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            ),
        ]
    )
    _, out, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "hi",
        {"type": "object"},
        lambda _wd: None,
        protocol="openai_responses",
        model="gpt-6.3-astra",
        endpoint="https://api.tokenkey.dev",
        api_key="sk-x",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=[],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: retry_opener,
    )
    assert out == {"ok": True}
    assert len(retry_opener.requests) == 2

    # 5. Output size cap raises AGENT_OUTPUT_LIMIT
    oversize_opener = _ScriptedOpener(
        [_FakeHTTPResponse(b"{" + b" " * (openai_runtime.MAX_OUTPUT_BYTES + 10) + b"}")]
    )
    with pytest.raises(agent.AgentExecutionError) as lim_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "hi",
            {"type": "object"},
            lambda _wd: None,
            protocol="openai_responses",
            model="gpt-6.3-astra",
            endpoint="https://api.tokenkey.dev",
            api_key="sk-x",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=[],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: oversize_opener,
        )
    assert lim_exc.value.code == "AGENT_OUTPUT_LIMIT"


def test_heterogeneous_protocol_failover_openai_to_claude_and_back(monkeypatch):
    # Scenario A: Primary OpenAI Responses endpoint returns HTTP 400 (hard fail) ->
    # automatically fails over to backup Claude CLI endpoint (auto resolves claude-* -> anthropic_cli).
    seen_calls: list[tuple[str, str]] = []

    def _fake_openai(*args, **kwargs):
        seen_calls.append(("openai", kwargs["protocol"] + ":" + kwargs["model"]))
        raise agent.AgentExecutionError(
            "AGENT_FAILED", "HTTP 400: invalid_request_error / unsupported"
        )

    real_popen = agent.subprocess.Popen

    def _fake_popen(*args, **kwargs):
        cmd = args[0] if args else []
        if not any("claude" in str(part) for part in cmd):
            return real_popen(*args, **kwargs)
        seen_calls.append(("claude_cli", cmd[cmd.index("--model") + 1]))
        stdout_f = kwargs["stdout"]
        envelope = {
            "is_error": False,
            "subtype": "success",
            "usage": {"input_tokens": 222, "output_tokens": 33},
            "total_cost_usd": 0.015,
            "structured_output": {"result": "from-claude"},
        }
        stdout_f.write(json.dumps(envelope).encode("utf-8"))
        stdout_f.flush()
        return SimpleNamespace(pid=99998, returncode=0, poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(agent, "invoke_openai_sandbox_endpoint", _fake_openai)
    monkeypatch.setattr(agent.shutil, "which", lambda *_a, **_kw: "/usr/bin/claude")
    monkeypatch.setattr(agent.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(agent, "_stop_process", lambda *_a, **_kw: None)

    out, prov = agent.invoke_claude_sandbox(
        "test heterogeneous failover",
        {"type": "object"},
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        {
            "max_attempts": 3,
            "endpoints": [
                {
                    "endpoint_id": "ep-openai",
                    "name": "OpenAI 主节点",
                    "provider_base_url": "https://api.tokenkey.dev",
                    "api_key": "sk-oai",
                    "model": "gpt-6.3-astra",
                    "protocol": "openai_responses",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-claude",
                    "name": "Claude 备节点",
                    "provider_base_url": "https://api.anthropic.example",
                    "api_key": "sk-ant",
                    "model": "claude-sonnet-4-6",
                    "protocol": "auto",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out == {"result": "from-claude"}
    assert seen_calls == [
        ("openai", "openai_responses:gpt-6.3-astra"),
        ("claude_cli", "claude-sonnet-4-6"),
    ]
    assert prov["protocol"] == "anthropic_cli"
    assert prov["endpoint_id"] == "ep-claude"
    assert [t["protocol"] for t in prov["attempt_trace"]] == ["openai_responses", "anthropic_cli"]

    # Scenario B: Primary Claude CLI endpoint fails because claude CLI is not installed ->
    # fails over cleanly to backup OpenAI Chat endpoint WITHOUT blocking on claude CLI!
    monkeypatch.setattr(agent.shutil, "which", lambda *_a, **_kw: None)

    def _fake_openai_ok(*args, **kwargs):
        return (
            {
                "subtype": "success",
                "is_error": False,
                "structured_output": {"result": "from-openai-chat"},
                "usage": {"input_tokens": 50, "output_tokens": 10},
                "total_cost_usd": None,
                "_protocol": kwargs["protocol"],
            },
            {"result": "from-openai-chat"},
            "prompt",
            "exec-oai",
            "2026-12-29T00:00:00+00:00",
            25,
        )

    monkeypatch.setattr(agent, "invoke_openai_sandbox_endpoint", _fake_openai_ok)
    out2, prov2 = agent.invoke_claude_sandbox(
        "test missing claude failover",
        {"type": "object"},
        lambda wd: None,
        {
            "max_attempts": 2,
            "endpoints": [
                {
                    "endpoint_id": "ep-cli",
                    "name": "Claude 主节点",
                    "provider_base_url": "https://api.anthropic.example",
                    "api_key": "sk-ant",
                    "model": "claude-sonnet-4-6",
                    "protocol": "anthropic_cli",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-chat",
                    "name": "OpenAI Chat 备节点",
                    "provider_base_url": "https://api.tokenkey.dev",
                    "api_key": "sk-oai",
                    "model": "gpt-6.3-astra",
                    "protocol": "openai_chat",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out2 == {"result": "from-openai-chat"}
    assert prov2["protocol"] == "openai_chat"
    assert prov2["attempt_trace"][0]["error_code"] == "AGENT_CLI_MISSING"


def test_db_and_web_endpoint_protocol_roundtrip(tmp_path: Path, monkeypatch):
    import subprocess
    import tempfile

    from tests.test_dual_loop_workflows import _pg_bin

    initdb = _pg_bin("initdb")
    pg_ctl = _pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("PostgreSQL binaries not installed")

    pg_dir = tmp_path / "pgdata"
    with tempfile.TemporaryDirectory(prefix="mb-pg-", dir="/tmp") as sock_root:
        sock_dir = Path(sock_root)
        subprocess.run(
            [
                initdb,
                "-D",
                str(pg_dir),
                "-U",
                "postgres",
                "-A",
                "trust",
                "--no-locale",
                "--encoding=UTF8",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                str(pg_dir),
                "-o",
                f"-k {sock_dir} -c listen_addresses=",
                "-l",
                str(tmp_path / "pg.log"),
                "start",
            ],
            check=True,
            capture_output=True,
        )
        try:
            monkeypatch.setenv(
                "MATERIALSPACE_DSN", f"host={sock_dir} dbname=postgres user=postgres"
            )
            with db.connect() as conn:
                db.init_schema(conn)
                db.upsert_account(conn, "researcher", "pw-test")
                cfg = db.load_model_settings(conn, include_secret=False)
                assert cfg["endpoints"][0]["protocol"] == "auto"

                db.upsert_model_endpoint(
                    conn,
                    endpoint_id="ep-primary",
                    name="主节点",
                    provider_base_url="https://api.tokenkey.dev",
                    api_key="sk-primary-1234",
                    model="gpt-6.3-astra",
                    protocol="openai_responses",
                    actor="researcher",
                )
                cfg2 = db.load_model_settings(conn, include_secret=False)
                assert cfg2["endpoints"][0]["protocol"] == "openai_responses"
                assert cfg2["protocol"] == "openai_responses"

                with pytest.raises(ValueError, match="不支持的请求协议"):
                    db.upsert_model_endpoint(
                        conn,
                        name="坏协议",
                        provider_base_url="https://bad.example",
                        api_key="sk-bad",
                        model="m",
                        protocol="invalid_proto",
                        actor="researcher",
                    )
                conn.commit()

            app = web.create_app()
            client = app.test_client()
            login_html = client.get("/login").get_data(as_text=True)
            csrf = re.search(r'name="_csrf" value="([^"]+)"', login_html).group(1)
            client.post(
                "/login", data={"_csrf": csrf, "username": "researcher", "password": "pw-test"}
            )

            rt_html = client.get("/settings?tab=runtime").get_data(as_text=True)
            assert openai_runtime.PROTOCOL_LABELS["openai_responses"] in rt_html
            assert openai_runtime.PROTOCOL_LABELS["agy_cli"] in rt_html
            assert openai_runtime.PROTOCOL_LABELS["codex_cli"] in rt_html
            csrf2 = re.search(r'name="_csrf" value="([^"]+)"', rt_html).group(1)
            res = client.post(
                "/settings/endpoints",
                data={
                    "_csrf": csrf2,
                    "name": "Chat 备用节点",
                    "provider_base_url": "https://chat-backup.example",
                    "model": "gpt-6.3-astra",
                    "protocol": "openai_chat",
                    "api_key": "sk-chat-9999",
                    "proxy_url": "",
                    "enabled": "1",
                },
                follow_redirects=True,
            )
            body = res.get_data(as_text=True)
            assert res.status_code == 200
            assert "Chat 备用节点" in body
            assert openai_runtime.PROTOCOL_LABELS["openai_chat"] in body
        finally:
            subprocess.run(
                [pg_ctl, "-D", str(pg_dir), "-m", "immediate", "stop"], capture_output=True
            )


def test_openai_responses_and_chat_multi_turn_usage_cost():
    final_json = {
        "precision_rate": 1.0,
        "recall_rate": 1.0,
        "summary": "ok",
        "flagged_items": [],
        "missed_candidates": [],
    }

    def _setup(work_dir: Path) -> None:
        (work_dir / "source").mkdir(parents=True)
        (work_dir / "source" / "fulltext.md").write_text("hello", encoding="utf-8")

    # 1. Responses multi-turn usage.cost summation
    resp_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "id": "resp_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "Read",
                            "arguments": json.dumps({"file_path": "source/fulltext.md"}),
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 10, "cost": 0.012345},
                }
            ),
            _FakeHTTPResponse(
                {
                    "id": "resp_2",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps(final_json)}],
                        }
                    ],
                    "usage": {"input_tokens": 200, "output_tokens": 20, "cost": 0.023456},
                }
            ),
        ]
    )
    env_resp, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "核验",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="openai_responses",
        model="gpt-5",
        endpoint="https://api.tokenkey.dev",
        api_key="sk-test",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="low",
        system_prompt="",
        opener_factory=lambda _p: resp_opener,
    )
    assert env_resp["total_cost_usd"] == 0.035801

    # 2. Chat multi-turn usage.cost + top-level body.cost fallback
    chat_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "id": "chat_1",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc_1",
                                        "type": "function",
                                        "function": {
                                            "name": "Read",
                                            "arguments": json.dumps(
                                                {"file_path": "source/fulltext.md"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "cost": 0.005},
                }
            ),
            _FakeHTTPResponse(
                {
                    "id": "chat_2",
                    "choices": [
                        {"message": {"role": "assistant", "content": json.dumps(final_json)}}
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 10},
                    "cost": 0.0075,
                }
            ),
        ]
    )
    env_chat, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "核验",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="openai_chat",
        model="gpt-5",
        endpoint="https://api.tokenkey.dev",
        api_key="sk-test",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="low",
        system_prompt="",
        opener_factory=lambda _p: chat_opener,
    )
    assert env_chat["total_cost_usd"] == 0.0125

    # 3. None when cost is absent (and invalid values ignored)
    no_cost_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "id": "resp_none",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps(final_json)}],
                        }
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "cost": True},
                    "cost": -1.0,
                }
            )
        ]
    )
    env_none, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "核验",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="openai_responses",
        model="gpt-5",
        endpoint="https://api.tokenkey.dev",
        api_key="sk-test",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="low",
        system_prompt="",
        opener_factory=lambda _p: no_cost_opener,
    )
    assert env_none["total_cost_usd"] is None


def test_gemini_v1beta_parallel_tool_loop_thought_signature_png_and_usage():
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    def _setup(work_dir: Path) -> None:
        src = work_dir / "source"
        (src / "page_images").mkdir(parents=True)
        (src / "metadata.json").write_text('{"id":"p106"}', encoding="utf-8")
        (src / "fulltext.md").write_text("## Page 1\nThermal shrinkage 10%", encoding="utf-8")
        (src / "page_images" / "page-001.png").write_bytes(png_bytes)

    final_json = {
        "precision_rate": 0.99,
        "recall_rate": 0.98,
        "summary": "Gemini v1beta 并行工具调用验收通过",
        "flagged_items": [],
        "missed_candidates": [],
    }

    opener = _ScriptedOpener(
        [
            # Turn 1: 3 parallel function calls (including PNG Read) with thoughtSignature
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "thinking...", "thought": True},
                                    {
                                        "functionCall": {
                                            "id": "fc_1",
                                            "name": "Read",
                                            "args": {"file_path": "source/metadata.json"},
                                        },
                                        "thoughtSignature": "SIG_ABC_123",
                                    },
                                    {
                                        "functionCall": {
                                            "name": "Read",
                                            "args": {"file_path": "source/fulltext.md"},
                                        }
                                    },
                                    {
                                        "functionCall": {
                                            "name": "Read",
                                            "args": {
                                                "file_path": "source/page_images/page-001.png"
                                            },
                                        }
                                    },
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 500,
                        "candidatesTokenCount": 40,
                        "thoughtsTokenCount": 60,
                        "cachedContentTokenCount": 120,
                        "cost": 0.004,
                    },
                }
            ),
            # Turn 2: final structured JSON output
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "internal thought", "thought": True},
                                    {"text": json.dumps(final_json, ensure_ascii=False)},
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 900,
                        "candidatesTokenCount": 80,
                        "thoughtsTokenCount": 20,
                        "cost": 0.006,
                    },
                }
            ),
        ]
    )

    env, output, _prompt, _eid, _started, _dur = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "读取文件与图片后返回审计 JSON",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-gem-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read", "Grep", "Glob"],
        effort="medium",
        system_prompt="只输出 JSON",
        opener_factory=lambda _p: opener,
    )

    assert output["summary"] == "Gemini v1beta 并行工具调用验收通过"
    assert env["_protocol"] == "gemini_v1beta"
    assert env["turns"] == 2
    assert env["_images_loaded"] == 1
    assert env["_page_image_count"] == 1
    assert env["usage"] == {
        "input_tokens": 1400,
        "output_tokens": 200,
        "cache_read_input_tokens": 120,
    }
    assert env["total_cost_usd"] == 0.01

    assert len(opener.requests) == 2
    req1_url = opener.requests[0]["url"]
    req1_body = opener.requests[0]["body"]
    req1_headers = opener.requests[0]["headers"]
    assert req1_url == (
        "https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )
    hdrs_low = {k.lower(): v for k, v in req1_headers.items()}
    assert hdrs_low.get("x-goog-api-key") == "sk-gem-secret"
    assert "authorization" not in hdrs_low
    assert req1_body["systemInstruction"]["parts"][0]["text"].startswith("只输出 JSON")
    assert req1_body["generationConfig"]["responseMimeType"] == "application/json"
    assert (
        req1_body["generationConfig"]["maxOutputTokens"] == openai_runtime.GEMINI_MAX_OUTPUT_TOKENS
    )
    assert req1_body["generationConfig"]["responseJsonSchema"] == schemas.AUDIT_REPORT_SCHEMA
    assert req1_body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MEDIUM"}
    assert "functionDeclarations" in req1_body["tools"][0]
    # additionalProperties must be stripped from Gemini tool parameters
    for decl in req1_body["tools"][0]["functionDeclarations"]:
        assert "additionalProperties" not in decl["parameters"]

    # Turn 2 must echo model parts verbatim (including thoughtSignature) + 3 functionResponse + inlineData PNG
    req2_body = opener.requests[1]["body"]
    assert len(req2_body["contents"]) == 3
    model_turn = req2_body["contents"][1]
    assert model_turn["role"] == "model"
    assert model_turn["parts"][1]["thoughtSignature"] == "SIG_ABC_123"
    user_turn = req2_body["contents"][2]
    assert user_turn["role"] == "user"
    fn_resps = [p["functionResponse"] for p in user_turn["parts"] if "functionResponse" in p]
    assert len(fn_resps) == 3
    assert fn_resps[0]["id"] == "fc_1"
    assert "id" not in fn_resps[1]
    assert "id" not in fn_resps[2]
    assert "p106" in fn_resps[0]["response"]["content"]
    assert "Thermal shrinkage 10%" in fn_resps[1]["response"]["content"]
    inline_imgs = [p["inlineData"] for p in user_turn["parts"] if "inlineData" in p]
    assert len(inline_imgs) == 1
    assert inline_imgs[0]["mimeType"] == "image/png"

    # Error path: AGENT_MAX_TURNS preserves accumulated usage/cost; HTTP 400 surfaces Gemini status/message
    max_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "Read",
                                            "args": {"file_path": "source/metadata.json"},
                                        }
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 100,
                        "candidatesTokenCount": 10,
                        "cost": 0.002,
                    },
                }
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as max_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "test",
            schemas.AUDIT_REPORT_SCHEMA,
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            max_turns=1,
            opener_factory=lambda _p: max_opener,
        )
    assert max_exc.value.code == "AGENT_MAX_TURNS"
    assert max_exc.value.failed_provenance == {
        "usage": {"input_tokens": 100, "output_tokens": 10},
        "total_cost_usd": 0.002,
    }

    err_opener = _ScriptedOpener(
        [
            _make_http_error(
                400,
                {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "bad schema for sk-gem-secret",
                    }
                },
                url="https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse",
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as err_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "test",
            schemas.AUDIT_REPORT_SCHEMA,
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: err_opener,
        )
    assert "INVALID_ARGUMENT" in str(err_exc.value)
    assert "sk-gem-secret" not in str(err_exc.value)
    assert "[REDACTED]" in str(err_exc.value)

    # Schemaless {"type": "object"} omits responseJsonSchema; gemini-2.5-* omits thinkingLevel
    compat_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"role": "model", "parts": [{"text": '{"ok": true}'}]},
                        }
                    ]
                }
            )
        ]
    )
    _env_c, out_c, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "compat check",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-2.5-pro",
        endpoint="https://gemini.example.com",
        api_key="sk-gem-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="medium",
        system_prompt="",
        opener_factory=lambda _p: compat_opener,
    )
    assert out_c == {"ok": True}
    compat_gen_cfg = compat_opener.requests[0]["body"]["generationConfig"]
    assert "responseJsonSchema" not in compat_gen_cfg
    assert "thinkingConfig" not in compat_gen_cfg

    # Body-level error envelope redacts api_key
    body_err_opener = _ScriptedOpener(
        [_FakeHTTPResponse({"error": {"code": 500, "message": "boom with sk-gem-secret"}})]
    )
    with pytest.raises(agent.AgentExecutionError) as body_err_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "body err",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: body_err_opener,
        )
    assert body_err_exc.value.code == "AGENT_FAILED"
    assert "sk-gem-secret" not in str(body_err_exc.value)
    assert "[REDACTED]" in str(body_err_exc.value)

    # promptFeedback.blockReason surfaced when candidates missing
    fb_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "promptFeedback": {
                        "blockReason": "SAFETY",
                        "blockReasonMessage": "blocked input",
                    }
                }
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as fb_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "fb err",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: fb_opener,
        )
    assert fb_exc.value.code == "AGENT_INVALID_JSON"
    assert "blockReason=SAFETY" in str(fb_exc.value)

    # finishReason surfaced when content.parts missing (e.g., MALFORMED_FUNCTION_CALL)
    no_parts_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "finishReason": "MALFORMED_FUNCTION_CALL",
                            "finishMessage": "invalid call syntax",
                        }
                    ]
                }
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as no_parts_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "no parts err",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: no_parts_opener,
        )
    assert no_parts_exc.value.code == "AGENT_INVALID_JSON"
    assert "finishReason=MALFORMED_FUNCTION_CALL" in str(no_parts_exc.value)

    # finishReason == MAX_TOKENS surfaced when JSON is truncated
    trunc_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(
                {
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"role": "model", "parts": [{"text": '{"summary": "cut'}]},
                        }
                    ]
                }
            )
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as trunc_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "trunc err",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-gem-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: trunc_opener,
        )
    assert trunc_exc.value.code == "AGENT_INVALID_JSON"
    assert "finishReason=MAX_TOKENS" in str(trunc_exc.value)


def test_agent_sandbox_gemini_v1beta_auto_dispatch_and_failover(monkeypatch):
    # Case 1: protocol="auto" with gemini-4-neon dispatches through agent._invoke_single_endpoint -> gemini_v1beta
    seen: list[tuple[str, str]] = []

    def _fake_ok(*args, **kwargs):
        seen.append((kwargs["protocol"], kwargs["model"]))
        return (
            {
                "subtype": "success",
                "is_error": False,
                "protocol": kwargs["protocol"],
                "_protocol": kwargs["protocol"],
                "turns": 2,
                "usage": {"input_tokens": 300, "output_tokens": 50},
                "total_cost_usd": 0.005,
                "structured_output": {"result": "from-gemini"},
            },
            {"result": "from-gemini"},
            "prompt",
            "exec-gem-1",
            "2026-12-31T00:00:00+00:00",
            120,
        )

    monkeypatch.setattr(agent, "invoke_openai_sandbox_endpoint", _fake_ok)
    monkeypatch.setattr(agent.shutil, "which", lambda *_a, **_kw: None)

    out, prov = agent.invoke_claude_sandbox(
        "test gemini auto dispatch",
        {"type": "object"},
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        {
            "max_attempts": 2,
            "endpoints": [
                {
                    "endpoint_id": "ep-gem",
                    "name": "Gemini 主节点",
                    "provider_base_url": "https://gemini.example.com",
                    "api_key": "sk-gem",
                    "model": "gemini-4-neon",
                    "protocol": "gemini_v1beta",
                    "enabled": True,
                }
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out == {"result": "from-gemini"}
    assert seen == [("gemini_v1beta", "gemini-4-neon")]
    assert prov["protocol"] == "gemini_v1beta"
    assert prov["agent"] == "gemini_v1beta"
    assert prov["endpoint_id"] == "ep-gem"

    # Case 2: Primary Gemini v1beta returns transient HTTP 503 -> fails over to backup OpenAI Responses
    failover_calls: list[tuple[str, str]] = []

    def _fake_failover(*args, **kwargs):
        failover_calls.append((kwargs["protocol"], kwargs["model"]))
        if kwargs["protocol"] == "gemini_v1beta":
            raise agent.AgentExecutionError("AGENT_FAILED", "HTTP 503: UNAVAILABLE")
        return (
            {
                "subtype": "success",
                "is_error": False,
                "protocol": kwargs["protocol"],
                "_protocol": kwargs["protocol"],
                "turns": 1,
                "usage": {"input_tokens": 200, "output_tokens": 40},
                "total_cost_usd": 0.003,
                "structured_output": {"result": "from-openai-backup"},
            },
            {"result": "from-openai-backup"},
            "prompt",
            "exec-oai-2",
            "2026-12-31T00:00:00+00:00",
            90,
        )

    monkeypatch.setattr(agent, "invoke_openai_sandbox_endpoint", _fake_failover)

    out2, prov2 = agent.invoke_claude_sandbox(
        "test gemini failover",
        {"type": "object"},
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        {
            "max_attempts": 3,
            "endpoints": [
                {
                    "endpoint_id": "ep-gem",
                    "name": "Gemini 主节点",
                    "provider_base_url": "https://gemini.example.com",
                    "api_key": "sk-gem",
                    "model": "models/gemini-4-neon",
                    "protocol": "gemini_v1beta",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-oai",
                    "name": "OpenAI 备节点",
                    "provider_base_url": "https://api.example.com",
                    "api_key": "sk-oai",
                    "model": "gpt-6.3-astra",
                    "protocol": "openai_responses",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out2 == {"result": "from-openai-backup"}
    assert failover_calls == [
        ("gemini_v1beta", "models/gemini-4-neon"),
        ("openai_responses", "gpt-6.3-astra"),
    ]
    assert prov2["protocol"] == "openai_responses"
    assert prov2["endpoint_id"] == "ep-oai"
    assert [t["protocol"] for t in prov2["attempt_trace"]] == [
        "gemini_v1beta",
        "openai_responses",
    ]


def _encode_sse(events: list[dict | str]) -> bytes:
    lines: list[str] = []
    for item in events:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(f"data: {json.dumps(item, ensure_ascii=False)}")
        lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_gemini_v1beta_sse_streaming_merge_parallel_tools_split_json_and_usage(monkeypatch):
    monkeypatch.setattr(openai_runtime.time, "sleep", lambda _s: None)

    def _setup(work_dir: Path) -> None:
        src = work_dir / "source"
        src.mkdir(parents=True)
        (src / "a.txt").write_text("alpha=10", encoding="utf-8")
        (src / "b.txt").write_text("beta=20", encoding="utf-8")

    turn1_sse = _encode_sse(
        [
            ": keepalive comment",
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "thoughtSignature": "SIG_SSE_1",
                                    "functionCall": {
                                        "id": "call_1",
                                        "name": "Read",
                                        "args": {"file_path": "source/a.txt"},
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 600,
                    "candidatesTokenCount": 30,
                    "thoughtsTokenCount": 40,
                },
            },
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "id": "call_2",
                                        "name": "Read",
                                        "args": {"file_path": "source/b.txt"},
                                    }
                                }
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 600,
                    "candidatesTokenCount": 45,
                    "thoughtsTokenCount": 40,
                },
            },
            {
                "candidates": [
                    {"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": ""}]}}
                ],
                "usageMetadata": {
                    "promptTokenCount": 600,
                    "candidatesTokenCount": 45,
                    "thoughtsTokenCount": 40,
                    "cost": 0.003,
                },
            },
            {"candidates": [{"content": {"role": "model", "parts": []}}]},
            "data: [DONE]",
        ]
    )

    # Split JSON string mid-value across two SSE events (must join with "" not "\n")
    turn2_sse = _encode_sse(
        [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "text": '{"precision_rate": 1.0, "recall_rate": 1.0, "summary": "SSE 拼接'
                                }
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 800,
                    "candidatesTokenCount": 20,
                    "thoughtsTokenCount": 50,
                },
            },
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "text": '无换行成功", "flagged_items": [], "missed_candidates": []}'
                                }
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 800,
                    "candidatesTokenCount": 35,
                    "thoughtsTokenCount": 50,
                },
            },
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [{"thoughtSignature": "SIG_SSE_2", "text": ""}],
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 800,
                    "candidatesTokenCount": 35,
                    "thoughtsTokenCount": 50,
                    "cost": 0.004,
                },
            },
        ]
    )

    sse_hdrs = {"Content-Type": "text/event-stream; charset=utf-8"}
    opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(turn1_sse, headers=sse_hdrs),
            _FakeHTTPResponse(turn2_sse, headers=sse_hdrs),
        ]
    )
    env, out, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "read both files",
        schemas.AUDIT_REPORT_SCHEMA,
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="low",
        system_prompt="",
        opener_factory=lambda _p: opener,
    )
    assert out["summary"] == "SSE 拼接无换行成功"
    assert env["turns"] == 2
    # Cumulative usage across 2 turns must NOT double-count per-chunk SSE usageMetadata:
    # Turn1: input=600, output=45+40=85; Turn2: input=800, output=35+50=85
    assert env["usage"] == {"input_tokens": 1400, "output_tokens": 170}
    assert env["total_cost_usd"] == 0.007

    # Turn 2 must echo Turn 1 parallel functionCalls + thoughtSignature verbatim (without trailing empty {"text": ""})
    model_parts = opener.requests[1]["body"]["contents"][1]["parts"]
    assert len(model_parts) == 2
    assert model_parts[0]["thoughtSignature"] == "SIG_SSE_1"
    assert model_parts[0]["functionCall"]["id"] == "call_1"
    assert model_parts[1]["functionCall"]["id"] == "call_2"
    req1_hdrs = {k.lower(): v for k, v in opener.requests[0]["headers"].items()}
    assert "text/event-stream" in req1_hdrs.get("accept", "")

    # Empty SSE stream -> AGENT_INVALID_JSON
    empty_opener = _ScriptedOpener(
        [_FakeHTTPResponse(b": ping\n\ndata: [DONE]\n\n", headers=sse_hdrs)]
    )
    with pytest.raises(agent.AgentExecutionError) as empty_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "empty",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: empty_opener,
        )
    assert empty_exc.value.code == "AGENT_INVALID_JSON"

    # SSE error chunk -> AGENT_FAILED with API key redacted
    err_sse = _encode_sse([{"error": {"code": 500, "message": "upstream fail sk-sse-secret"}}])
    err_opener = _ScriptedOpener([_FakeHTTPResponse(err_sse, headers=sse_hdrs)])
    with pytest.raises(agent.AgentExecutionError) as err_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "err",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: err_opener,
        )
    assert err_exc.value.code == "AGENT_FAILED"
    assert "sk-sse-secret" not in str(err_exc.value)
    assert "[REDACTED]" in str(err_exc.value)

    # SSE promptFeedback block -> AGENT_INVALID_JSON with blockReason
    fb_sse = _encode_sse([{"promptFeedback": {"blockReason": "SAFETY"}}])
    fb_opener = _ScriptedOpener([_FakeHTTPResponse(fb_sse, headers=sse_hdrs)])
    with pytest.raises(agent.AgentExecutionError) as fb_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "fb",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: fb_opener,
        )
    assert fb_exc.value.code == "AGENT_INVALID_JSON"
    assert "blockReason=SAFETY" in str(fb_exc.value)

    # SSE stream exceeding MAX_OUTPUT_BYTES -> AGENT_OUTPUT_LIMIT
    huge_line = b"data: " + (b"x" * (openai_runtime.MAX_OUTPUT_BYTES + 128)) + b"\n\n"
    huge_opener = _ScriptedOpener([_FakeHTTPResponse(huge_line, headers=sse_hdrs)])
    with pytest.raises(agent.AgentExecutionError) as huge_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "huge",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: huge_opener,
        )
    assert huge_exc.value.code == "AGENT_OUTPUT_LIMIT"

    # SSE transient TimeoutError on attempt 1 automatically retries and succeeds on attempt 2
    ok_sse = _encode_sse(
        [
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": '{"ok": true}'}]},
                    }
                ]
            }
        ]
    )
    retry_opener = _ScriptedOpener(
        [TimeoutError("stalled upstream SSE"), _FakeHTTPResponse(ok_sse, headers=sse_hdrs)]
    )
    _env_r, out_r, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "retry on sse timeout",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: retry_opener,
    )
    assert out_r == {"ok": True}
    assert len(retry_opener.requests) == 2

    # Exhausted SSE TimeoutErrors raise AGENT_TIMEOUT
    exhausted_opener = _ScriptedOpener([TimeoutError("t1"), TimeoutError("t2"), TimeoutError("t3")])
    with pytest.raises(agent.AgentExecutionError) as to_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "exhausted timeout",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: exhausted_opener,
        )
    assert to_exc.value.code == "AGENT_TIMEOUT"
    assert "首包/空闲超时" in str(to_exc.value)
    assert len(exhausted_opener.requests) == openai_runtime.TRANSPORT_MAX_RETRIES + 1

    # Truncated SSE stream (EOF without finishReason) retries automatically and succeeds
    trunc_sse = _encode_sse(
        [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": '{"ok": tr'}],
                        }
                    }
                ]
            }
        ]
    )
    trunc_retry_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(trunc_sse, headers=sse_hdrs),
            _FakeHTTPResponse(ok_sse, headers=sse_hdrs),
        ]
    )
    _env_tr, out_tr, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "retry truncated sse",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: trunc_retry_opener,
    )
    assert out_tr == {"ok": True}
    assert len(trunc_retry_opener.requests) == 2

    # Exhausted truncated SSE streams raise AGENT_FAILED with clear diagnostic
    trunc_exhausted_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(trunc_sse, headers=sse_hdrs),
            _FakeHTTPResponse(trunc_sse, headers=sse_hdrs),
            _FakeHTTPResponse(trunc_sse, headers=sse_hdrs),
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as trunc_fail_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "exhausted truncated sse",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-sse-secret",
            proxy_url="",
            timeout=30,
            budget=1.0,
            tools=["Read"],
            effort="",
            system_prompt="",
            opener_factory=lambda _p: trunc_exhausted_opener,
        )
    assert trunc_fail_exc.value.code == "AGENT_FAILED"
    assert "未收到 finishReason" in str(trunc_fail_exc.value)
    assert len(trunc_exhausted_opener.requests) == openai_runtime.TRANSPORT_MAX_RETRIES + 1

    # Non-blocking promptFeedback (safetyRatings only, no blockReason) without finishReason still retries
    nb_pf_sse = _encode_sse(
        [
            {
                "promptFeedback": {"safetyRatings": [{"category": "HARM_CATEGORY_HARASSMENT"}]},
                "candidates": [{"content": {"role": "model", "parts": [{"text": '{"ok": tr'}]}}],
            }
        ]
    )
    nb_pf_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(nb_pf_sse, headers=sse_hdrs),
            _FakeHTTPResponse(ok_sse, headers=sse_hdrs),
        ]
    )
    _env_nb, out_nb, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "non-blocking promptFeedback retry",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=300,
        budget=1.0,
        tools=["Read"],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: nb_pf_opener,
    )
    assert out_nb == {"ok": True}
    assert len(nb_pf_opener.requests) == 2
    # open_timeout must be clamped to SSE_TTFB_TIMEOUT_SECONDS (150s) when stage timeout=300s
    assert nb_pf_opener.requests[0]["timeout"] == openai_runtime.SSE_TTFB_TIMEOUT_SECONDS

    # WHATWG SSE line splitting: literal U+2028/U+2029 inside JSON, UTF-8 BOM, CRLF, and multi-line data:
    u2028_part1 = '{"candidates":[{"finishReason":"STOP",'
    u2028_part2 = '"content":{"role":"model","parts":[{"text":"{\\"note\\": \\"lineA\u2028lineB\u2029end\\"}"}]}}]}'
    bom_crlf_sse = ("\ufeffdata: " + u2028_part1 + "\r\ndata: " + u2028_part2 + "\r\n\r\n").encode(
        "utf-8"
    )
    # Single-line >65536B SSE payload with multi-byte UTF-8 Chinese spanning the 65536B readline boundary
    long_note = "材料热收缩" * 5000  # >75KB UTF-8 bytes
    long_sse = _encode_sse(
        [
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": json.dumps({"note": long_note}, ensure_ascii=False)}
                            ],
                        },
                    }
                ]
            }
        ]
    )
    assert len(long_sse) > 65536
    # URLError(TimeoutError) retries cleanly; gemini-2.0-flash uses 8192 maxOutputTokens
    edge_opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(bom_crlf_sse, headers=sse_hdrs),
            urllib.error.URLError(TimeoutError("mid-stream stall")),
            _FakeHTTPResponse(long_sse, headers=sse_hdrs),
        ]
    )
    _env_u, out_u, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "u2028 bom crlf",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-2.0-flash",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: edge_opener,
    )
    assert out_u == {"note": "lineA\u2028lineB\u2029end"}
    assert (
        edge_opener.requests[0]["body"]["generationConfig"]["maxOutputTokens"]
        == openai_runtime.GEMINI_LEGACY_MAX_OUTPUT_TOKENS
    )

    _env_l, out_l, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "long utf8 + urlerror retry",
        {"type": "object"},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-sse-secret",
        proxy_url="",
        timeout=30,
        budget=1.0,
        tools=["Read"],
        effort="",
        system_prompt="",
        opener_factory=lambda _p: edge_opener,
    )
    assert out_l == {"note": long_note}
    assert (
        edge_opener.requests[-1]["body"]["generationConfig"]["maxOutputTokens"]
        == openai_runtime.GEMINI_MAX_OUTPUT_TOKENS
    )

    # _merge_gemini_sse_events keeps thought and non-thought text coalesced separately
    merged_th = openai_runtime._merge_gemini_sse_events(
        [
            {"candidates": [{"content": {"parts": [{"text": "t1", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "t2", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": '{"a":'}]}}]},
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "1}"}]}}]},
        ]
    )
    assert merged_th["candidates"][0]["content"]["parts"] == [
        {"text": "t1t2", "thought": True},
        {"text": '{"a":1}'},
    ]


def test_gemini_helium_max_output_tokens_and_ttfb_timeout():
    assert openai_runtime.SSE_TTFB_TIMEOUT_SECONDS == 150.0
    assert openai_runtime._gemini_max_output_tokens("gemini-helium") == 262144
    assert openai_runtime._gemini_max_output_tokens("gemini-4-helium-medium") == 262144
    assert openai_runtime._gemini_max_output_tokens("gemini-4-neon") == 65536
    assert openai_runtime._gemini_max_output_tokens("gemini-2.0-flash") == 8192

    def _setup(wd: Path) -> None:
        (wd / "source").mkdir(exist_ok=True)
        (wd / "source" / "fulltext.md").write_text("demo", encoding="utf-8")

    sse_ok = (
        b'data: {"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"{\\"ok\\":true}"}]}}],'
        b'"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":10}}\n\n'
    )
    opener = _ScriptedOpener(
        [_FakeHTTPResponse(sse_ok, headers={"Content-Type": "text/event-stream"})]
    )
    _env, out, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "extract",
        {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        _setup,
        protocol="gemini_v1beta",
        model="models/gemini-helium",
        endpoint="https://gemini.example.com",
        api_key="sk-test",
        proxy_url="",
        timeout=300,
        budget=1.0,
        tools=["Read"],
        effort="low",
        system_prompt="",
        opener_factory=lambda _p: opener,
    )
    assert out == {"ok": True}
    req = opener.requests[0]
    assert req["timeout"] == 150.0
    assert req["body"]["generationConfig"]["maxOutputTokens"] == 262144
    sys_text = req["body"]["systemInstruction"]["parts"][0]["text"]
    assert "紧凑单行 JSON" in sys_text


def test_gemini_truncated_sse_retry_accumulates_usage(monkeypatch):
    monkeypatch.setattr(openai_runtime.time, "sleep", lambda _s: None)

    def _setup(wd: Path) -> None:
        (wd / "source").mkdir(exist_ok=True)
        (wd / "source" / "fulltext.md").write_text("demo", encoding="utf-8")

    # Attempt 1: truncated SSE (no finishReason) with usageMetadata
    sse_trunc = (
        b'data: {"candidates":[{"content":{"parts":[{"text":"{\\"ok\\":"}]}}],'
        b'"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":250,"thoughtsTokenCount":50,"cachedContentTokenCount":200}}\n\n'
    )
    # Attempt 2: complete SSE with STOP
    sse_ok = (
        b'data: {"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"{\\"ok\\":true}"}]}}],'
        b'"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":100,"thoughtsTokenCount":20,"cachedContentTokenCount":400}}\n\n'
    )
    opener = _ScriptedOpener(
        [
            _FakeHTTPResponse(sse_trunc, headers={"Content-Type": "text/event-stream"}),
            _FakeHTTPResponse(sse_ok, headers={"Content-Type": "text/event-stream"}),
        ]
    )
    env, out, *_ = openai_runtime.invoke_openai_sandbox_endpoint(
        lambda _wd: "extract",
        {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        _setup,
        protocol="gemini_v1beta",
        model="gemini-4-neon",
        endpoint="https://gemini.example.com",
        api_key="sk-test",
        proxy_url="",
        timeout=300,
        budget=1.0,
        tools=["Read"],
        effort="medium",
        system_prompt="",
        opener_factory=lambda _p: opener,
    )
    assert out == {"ok": True}
    assert env["usage"]["input_tokens"] == 2000
    assert env["usage"]["output_tokens"] == 420
    assert env["usage"]["cache_read_input_tokens"] == 600

    # Also verify failed_provenance carries accumulated retry usage when all retries truncate
    opener_fail = _ScriptedOpener(
        [
            _FakeHTTPResponse(sse_trunc, headers={"Content-Type": "text/event-stream"}),
            _FakeHTTPResponse(sse_trunc, headers={"Content-Type": "text/event-stream"}),
            _FakeHTTPResponse(sse_trunc, headers={"Content-Type": "text/event-stream"}),
        ]
    )
    with pytest.raises(agent.AgentExecutionError) as exc_info:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "extract",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-test",
            proxy_url="",
            timeout=300,
            budget=1.0,
            tools=["Read"],
            effort="medium",
            system_prompt="",
            opener_factory=lambda _p: opener_fail,
        )
    fp = exc_info.value.failed_provenance
    assert isinstance(fp, dict)
    assert fp["usage"]["input_tokens"] == 3000
    assert fp["usage"]["output_tokens"] == 900

    # Attempt 1 truncated SSE followed by Attempt 2 HTTPError(500) must still preserve Attempt 1 usage
    http_500 = urllib.error.HTTPError(
        "https://gemini.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse",
        500,
        "Internal Server Error",
        hdrs=None,
        fp=io.BytesIO(b'{"error":{"message":"backend hiccup"}}'),
    )
    opener_mixed = _ScriptedOpener(
        [
            _FakeHTTPResponse(sse_trunc, headers={"Content-Type": "text/event-stream"}),
            http_500,
        ]
    )
    with pytest.raises(agent.AgentExecutionError, match="HTTP 500") as mixed_exc:
        openai_runtime.invoke_openai_sandbox_endpoint(
            lambda _wd: "extract",
            {"type": "object"},
            _setup,
            protocol="gemini_v1beta",
            model="gemini-4-neon",
            endpoint="https://gemini.example.com",
            api_key="sk-test",
            proxy_url="",
            timeout=300,
            budget=1.0,
            tools=["Read"],
            effort="medium",
            system_prompt="",
            opener_factory=lambda _p: opener_mixed,
        )
    fp_mixed = mixed_exc.value.failed_provenance
    assert isinstance(fp_mixed, dict)
    assert fp_mixed["usage"]["input_tokens"] == 1000
    assert fp_mixed["usage"]["output_tokens"] == 300


def test_max_tokens_downgrades_effort_to_low_and_avoids_identical_retry(monkeypatch):
    def _setup(wd: Path) -> None:
        (wd / "source").mkdir(exist_ok=True)
        (wd / "source" / "fulltext.md").write_text("demo", encoding="utf-8")

    # Case 1: single endpoint at effort='medium' -> attempt 1 MAX_TOKENS -> attempt 2 downgrades to 'low' and succeeds
    calls_1: list[dict] = []

    def _fake_invoke_1(executable, prompt_builder, schema, sandbox_setup, **kwargs):
        calls_1.append({"model": kwargs["model"], "effort": kwargs["effort"]})
        if len(calls_1) == 1:
            raise agent.AgentExecutionError(
                "AGENT_INVALID_JSON",
                "Agent 未返回合法 JSON 结构化结果: Unterminated string [finishReason=MAX_TOKENS]",
                failed_provenance={"usage": {"input_tokens": 500, "output_tokens": 65536}},
            )
        return (
            {
                "subtype": "success",
                "is_error": False,
                "usage": {"input_tokens": 500, "output_tokens": 42000},
                "_protocol": "gemini_v1beta",
            },
            {"ok": True},
            "prompt",
            "exec-2",
            "2027-01-01T00:00:00+00:00",
            100,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_invoke_1)
    settings_1 = {
        "max_attempts": 2,
        "endpoints": [
            {
                "endpoint_id": "ep1",
                "name": "primary",
                "provider_base_url": "https://gemini.example.com",
                "api_key": "sk-1",
                "model": "gemini-4-neon",
                "protocol": "gemini_v1beta",
                "enabled": True,
                "proxy_url": "",
            }
        ],
        "agent_profiles": {
            "material_extract": {
                "effort": "medium",
                "allowed_tools": ["Read"],
            }
        },
    }
    out_1, prov_1 = agent.invoke_claude_sandbox(
        "extract",
        {"type": "object"},
        _setup,
        settings_1,
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert out_1 == {"ok": True}
    assert calls_1 == [
        {"model": "gemini-4-neon", "effort": "medium"},
        {"model": "gemini-4-neon", "effort": "low"},
    ]
    assert prov_1["effort"] == "low"
    assert prov_1["attempt_trace"][0]["effort_downgraded_to"] == "low"

    # Case 2: single endpoint ALREADY at effort='low' -> stops immediately after 1 attempt (no identical retry!)
    calls_2: list[dict] = []

    def _fake_invoke_2(executable, prompt_builder, schema, sandbox_setup, **kwargs):
        calls_2.append({"model": kwargs["model"], "effort": kwargs["effort"]})
        raise agent.AgentExecutionError(
            "AGENT_INVALID_JSON",
            "Agent 未返回合法 JSON 结构化结果: Unterminated string [finishReason=MAX_TOKENS]",
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_invoke_2)
    settings_2 = {
        **settings_1,
        "agent_profiles": {
            "material_extract": {
                "effort": "low",
                "allowed_tools": ["Read"],
            }
        },
    }
    with pytest.raises(agent.AgentExecutionError, match="MAX_TOKENS"):
        agent.invoke_claude_sandbox(
            "extract",
            {"type": "object"},
            _setup,
            settings_2,
            stage="material_extract",
            sleep_fn=lambda _s: None,
        )
    assert len(calls_2) == 1

    # Case 3: two endpoints (ep1 gemini-4-neon at low, ep2 gemini-helium) -> fails over to ep2 immediately
    calls_3: list[dict] = []

    def _fake_invoke_3(executable, prompt_builder, schema, sandbox_setup, **kwargs):
        calls_3.append({"model": kwargs["model"], "effort": kwargs["effort"]})
        if kwargs["model"] == "gemini-4-neon":
            raise agent.AgentExecutionError(
                "AGENT_INVALID_JSON",
                "Agent 未返回合法 JSON 结构化结果: Unterminated string [finishReason=MAX_TOKENS]",
            )
        return (
            {
                "subtype": "success",
                "is_error": False,
                "usage": {"input_tokens": 500, "output_tokens": 80000},
                "_protocol": "gemini_v1beta",
            },
            {"ok": True},
            "prompt",
            "exec-3",
            "2027-01-01T00:00:00+00:00",
            100,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_invoke_3)
    settings_3 = {
        **settings_2,
        "endpoints": [
            settings_1["endpoints"][0],
            {
                "endpoint_id": "ep2",
                "name": "helium-backup",
                "provider_base_url": "https://gemini.example.com",
                "api_key": "sk-2",
                "model": "gemini-helium",
                "protocol": "gemini_v1beta",
                "enabled": True,
                "proxy_url": "",
            },
        ],
    }
    out_3, prov_3 = agent.invoke_claude_sandbox(
        "extract",
        {"type": "object"},
        _setup,
        settings_3,
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert out_3 == {"ok": True}
    assert calls_3 == [
        {"model": "gemini-4-neon", "effort": "low"},
        {"model": "gemini-helium", "effort": "low"},
    ]
    assert prov_3["model"] == "gemini-helium"

    # Case 4: two endpoints at effort='medium', max_attempts=3 -> ep1 downgrades medium->low then dead,
    # ep2 receives fresh effort='medium' (per-endpoint downgrade does not leak across endpoints)
    calls_4: list[dict] = []

    def _fake_invoke_4(executable, prompt_builder, schema, sandbox_setup, **kwargs):
        calls_4.append({"model": kwargs["model"], "effort": kwargs["effort"]})
        if kwargs["model"] == "gemini-4-neon":
            raise agent.AgentExecutionError(
                "AGENT_INVALID_JSON",
                "Agent 未返回合法 JSON 结构化结果: Unterminated string [finishReason=MAX_TOKENS]",
            )
        return (
            {
                "subtype": "success",
                "is_error": False,
                "usage": {"input_tokens": 500, "output_tokens": 80000},
                "_protocol": "gemini_v1beta",
            },
            {"ok": True},
            "prompt",
            "exec-4",
            "2027-01-01T00:00:00+00:00",
            100,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_invoke_4)
    settings_4 = {
        **settings_1,
        "max_attempts": 3,
        "endpoints": settings_3["endpoints"],
    }
    out_4, prov_4 = agent.invoke_claude_sandbox(
        "extract",
        {"type": "object"},
        _setup,
        settings_4,
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert out_4 == {"ok": True}
    assert calls_4 == [
        {"model": "gemini-4-neon", "effort": "medium"},
        {"model": "gemini-4-neon", "effort": "low"},
        {"model": "gemini-helium", "effort": "medium"},
    ]
    assert prov_4["model"] == "gemini-helium"
    assert prov_4["effort"] == "medium"
