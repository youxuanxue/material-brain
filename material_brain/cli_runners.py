"""Sandboxed CLI builders and output parsers for Antigravity (`agy`) and Codex (`codex`) CLIs."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_CHILD_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
_PROXY_ENV_VARS = frozenset({"HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"})
_VALID_CLI_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})


def _make_agent_error(
    code: str, message: str, *, failed_provenance: dict | None = None
) -> Exception:
    from .agent import AgentExecutionError

    return AgentExecutionError(code, message, failed_provenance=failed_provenance)


def _base_child_env(proxy_url: str = "") -> dict[str, str]:
    """Strict allowlist environment for child CLI processes (filtering unsupported socks proxies)."""
    env: dict[str, str] = {}
    for name in _CHILD_ENV_ALLOWLIST:
        if name not in os.environ:
            continue
        val = os.environ[name]
        if name in _PROXY_ENV_VARS and val.strip().lower().startswith("socks"):
            continue
        env[name] = val

    explicit_proxy = (proxy_url or "").strip()
    if explicit_proxy:
        for name in _PROXY_ENV_VARS:
            env[name] = explicit_proxy
    return env


def strip_gemini_model_prefix(model: str) -> str:
    """Strip optional leading ``models/`` prefix (case-insensitive)."""
    s = (model or "").strip()
    if s.lower().startswith("models/"):
        return s[7:]
    return s


def normalize_openai_v1_base_url(endpoint: str) -> str:
    """Ensure base_url ends with ``/v1`` without duplicating it."""
    base = (endpoint or "").strip().rstrip("/")
    if not base:
        return ""
    if base.lower().endswith("/v1"):
        return base
    return f"{base}/v1"


def normalize_gemini_base_url(endpoint: str) -> str:
    """Normalize Gemini base_url by stripping trailing ``/``, ``/v1beta``, or ``/v1``."""
    base = (endpoint or "").strip().rstrip("/")
    while base:
        low = base.lower()
        if low.endswith("/v1beta"):
            base = base[:-7].rstrip("/")
        elif low.endswith("/v1"):
            base = base[:-3].rstrip("/")
        else:
            break
    return base


def _gemini_api_model_uri(endpoint: str, clean_model: str) -> str:
    norm_base = normalize_gemini_base_url(endpoint)
    parsed = urlsplit(norm_base)
    host_path = f"{parsed.netloc}{parsed.path}".rstrip("/")
    target = host_path or norm_base
    return f"gemini-api://{target}/models/{clean_model}"


def prepend_system_prompt(prompt: str, system_prompt: str) -> str:
    """Prepend optional system instructions when a CLI lacks a dedicated system-prompt flag."""
    sys_text = (system_prompt or "").strip()
    if not sys_text:
        return prompt
    return f"【系统约束】\n{sys_text}\n\n{prompt}"


def _extract_json_dict(raw_text: str) -> dict[str, Any]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise TypeError("expected dict output")
    return parsed


def _schema_allows_null(subschema: Any) -> bool:
    if not isinstance(subschema, dict):
        return False
    t = subschema.get("type")
    if t == "null":
        return True
    if isinstance(t, list) and "null" in t:
        return True
    for branch_key in ("anyOf", "oneOf"):
        branches = subschema.get(branch_key)
        if isinstance(branches, list) and any(_schema_allows_null(b) for b in branches):
            return True
    return False


def _redact_secret(text: str, api_key: str) -> str:
    if api_key and api_key in text:
        return text.replace(api_key, "[REDACTED]")
    return text


_STRICT_CONSTRAINT_KEYS = (
    "enum",
    "properties",
    "items",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
)
_STRICT_UNSUPPORTED_STRING_KEYS = frozenset({"minLength", "maxLength"})


def _make_nullable(subschema: dict[str, Any]) -> dict[str, Any]:
    if _schema_allows_null(subschema):
        return subschema
    # Keep enum / object / array / numeric / length constraints scoped to the non-null branch
    if any(k in subschema for k in _STRICT_CONSTRAINT_KEYS):
        return {"anyOf": [subschema, {"type": "null"}]}
    t = subschema.get("type")
    if isinstance(t, str):
        return {**subschema, "type": [t, "null"]}
    if isinstance(t, list):
        return {**subschema, "type": [*t, "null"]}
    if "anyOf" in subschema and isinstance(subschema["anyOf"], list):
        return {**subschema, "anyOf": [*subschema["anyOf"], {"type": "null"}]}
    return {"anyOf": [subschema, {"type": "null"}]}


def to_openai_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively adapt a JSON Schema to OpenAI strict mode (all properties required; optionals nullable)."""

    def _convert(node: Any) -> Any:
        if not isinstance(node, dict):
            return copy.deepcopy(node)
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _STRICT_UNSUPPORTED_STRING_KEYS:
                continue
            if k == "properties" and isinstance(v, dict):
                continue
            if k == "items":
                out[k] = _convert(v)
            elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
                out[k] = [_convert(b) for b in v]
            else:
                out[k] = copy.deepcopy(v)

        props = node.get("properties")
        if isinstance(props, dict):
            orig_req = set(node.get("required") or [])
            new_props: dict[str, Any] = {}
            for prop_name, prop_schema in props.items():
                converted = _convert(prop_schema)
                if prop_name not in orig_req and isinstance(converted, dict):
                    converted = _make_nullable(converted)
                new_props[prop_name] = converted
            out["properties"] = new_props
            out["required"] = list(new_props.keys())
            out["additionalProperties"] = False

        # OpenAI strict mode forbids multi-type arrays containing "null" alongside type-specific
        # constraints (e.g. type=["object", "null"] with "properties"); split into anyOf instead.
        out_type = out.get("type")
        if (
            isinstance(out_type, list)
            and "null" in out_type
            and any(k in out for k in _STRICT_CONSTRAINT_KEYS)
        ):
            non_null = [t for t in out_type if t != "null"]
            if non_null:
                non_null_branch = {
                    **out,
                    "type": non_null[0] if len(non_null) == 1 else non_null,
                }
                return {"anyOf": [non_null_branch, {"type": "null"}]}
        return out

    return _convert(schema)


def strip_optional_nulls(data: Any, orig_schema: Any) -> Any:
    """Drop ``None`` values injected solely for OpenAI strict-schema optional properties."""
    if not isinstance(orig_schema, dict):
        return data

    # Unwrap simple anyOf/oneOf to find matching object/array branch
    effective = orig_schema
    if "properties" not in effective and "items" not in effective:
        for branch_key in ("anyOf", "oneOf"):
            branches = effective.get(branch_key)
            if isinstance(branches, list):
                for br in branches:
                    if isinstance(br, dict) and (
                        (isinstance(data, dict) and "properties" in br)
                        or (isinstance(data, list) and "items" in br)
                    ):
                        effective = br
                        break

    if isinstance(data, dict):
        props = effective.get("properties")
        if not isinstance(props, dict):
            return data
        orig_req = set(effective.get("required") or [])
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            prop_schema = props.get(k)
            if v is None and k not in orig_req and not _schema_allows_null(prop_schema):
                continue
            cleaned[k] = strip_optional_nulls(v, prop_schema)
        return cleaned

    if isinstance(data, list):
        item_schema = effective.get("items")
        if isinstance(item_schema, dict):
            return [strip_optional_nulls(item, item_schema) for item in data]
        return data

    return data


# ---------------------------------------------------------------------------
# Antigravity CLI (`agy`) for Gemini models
# ---------------------------------------------------------------------------


def build_agy_settings(endpoint: str, model: str, work_dir: Path) -> dict[str, Any]:
    """Build session-scoped read-only & gateway BYOK settings for ``agy --settings``."""
    clean_model = strip_gemini_model_prefix(model)
    return {
        "modelProvider": "gemini",
        "agentMode": "",
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "sharedServer": "off",
        "customModelsConfig": {
            "customModels": {
                clean_model: {
                    "modelName": _gemini_api_model_uri(endpoint, clean_model),
                    "label": clean_model,
                }
            }
        },
        "permissions": {
            "allow": [f"read_file({work_dir.resolve()})"],
            "deny": [
                "write_file(*)",
                "command(*)",
                "read_url(*)",
                "execute_url(*)",
                "download_url(*)",
                "mcp(*)",
            ],
        },
    }


def build_agy_env(
    api_key: str, endpoint: str, agy_home: Path, *, proxy_url: str = ""
) -> dict[str, str]:
    """Strict allowlist environment with isolated ``HOME``/XDG dirs for ``agy`` CLI execution."""
    env = _base_child_env(proxy_url)
    env.update(
        {
            "HOME": str(agy_home),
            "XDG_CONFIG_HOME": str(agy_home / ".config"),
            "XDG_DATA_HOME": str(agy_home / ".local" / "share"),
            "XDG_STATE_HOME": str(agy_home / ".local" / "state"),
            "GEMINI_API_KEY": api_key,
            "GOOGLE_GEMINI_BASE_URL": normalize_gemini_base_url(endpoint),
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
    )
    return env


def build_agy_command(
    executable: str,
    model: str,
    prompt_arg: str,
    schema_path: Path,
    settings_path: Path,
    *,
    timeout: float,
    effort: str = "",
) -> list[str]:
    """Build headless read-only ``agy -p`` command."""
    cmd = [
        executable,
        "--no-server",
        "--sandbox",
        "-p",
        prompt_arg,
        "--model",
        strip_gemini_model_prefix(model),
        "--output-format",
        "json",
        "--json-schema",
        str(schema_path),
        "--print-timeout",
        f"{max(1, int(timeout))}s",
        "--disable-slash-commands",
        "--settings",
        str(settings_path),
    ]
    eff = (effort or "").strip().lower()
    if eff in _VALID_CLI_EFFORTS:
        cmd.extend(["--effort", eff])
    return cmd


def _normalize_agy_usage(raw_usage: Any) -> dict[str, int]:
    if not isinstance(raw_usage, dict):
        return {}
    out: dict[str, int] = {}
    for key in ("input_tokens", "output_tokens", "thinking_tokens"):
        val = raw_usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
    cache_read = raw_usage.get("cache_read_tokens")
    if cache_read is None:
        cache_read = raw_usage.get("cache_read_input_tokens")
    if isinstance(cache_read, int) and not isinstance(cache_read, bool) and cache_read > 0:
        out["cache_read_input_tokens"] = cache_read
    return out


def parse_agy_output(
    raw_stdout: bytes, raw_stderr: bytes, returncode: int, *, api_key: str = ""
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse ``agy --output-format json`` envelope and enforce SUCCESS + dict structured output."""
    parsed_env: dict[str, Any] | None = None
    stdout_text = raw_stdout.decode("utf-8", errors="replace").strip()
    if stdout_text:
        try:
            cand = json.loads(stdout_text)
            if isinstance(cand, dict):
                parsed_env = cand
        except ValueError:
            parsed_env = None

    usage = _normalize_agy_usage(parsed_env.get("usage") if parsed_env else None)
    failed_prov = {"usage": usage, "total_cost_usd": None} if usage else None

    if returncode != 0:
        detail = ""
        if parsed_env:
            detail = str(parsed_env.get("error") or parsed_env.get("response") or "").strip()
        if not detail:
            detail = raw_stderr.decode("utf-8", errors="replace").strip()
        detail = _redact_secret(detail, api_key)[:320]
        raise _make_agent_error(
            "AGENT_FAILED",
            f"agy CLI 退出失败（exit {returncode}）{': ' + detail if detail else ''}",
            failed_provenance=failed_prov,
        )

    if parsed_env is None:
        raise _make_agent_error(
            "AGENT_INVALID_JSON",
            "agy CLI 未返回合法 JSON 信封",
            failed_provenance=failed_prov,
        )

    status = str(parsed_env.get("status") or "").strip().upper()
    if status != "SUCCESS":
        err_msg = _redact_secret(
            str(parsed_env.get("error") or f"status={status or 'UNKNOWN'}").strip(), api_key
        )[:320]
        raise _make_agent_error(
            "AGENT_FAILED",
            f"agy CLI 执行失败: {err_msg}",
            failed_provenance=failed_prov,
        )

    output = parsed_env.get("structured_output")
    if output is None:
        resp_text = parsed_env.get("response")
        if isinstance(resp_text, str) and resp_text.strip():
            try:
                output = _extract_json_dict(resp_text)
            except (ValueError, TypeError) as exc:
                raise _make_agent_error(
                    "AGENT_INVALID_JSON",
                    f"agy CLI 未返回合法 JSON 结构化结果: {_redact_secret(str(exc), api_key)}",
                    failed_provenance=failed_prov,
                ) from None
    if not isinstance(output, dict):
        raise _make_agent_error(
            "AGENT_INVALID_JSON",
            "agy CLI 响应缺少结构化 JSON 对象",
            failed_provenance=failed_prov,
        )

    envelope = {
        "subtype": "success",
        "is_error": False,
        "protocol": "agy_cli",
        "conversation_id": parsed_env.get("conversation_id", ""),
        "turns": parsed_env.get("num_turns"),
        "structured_output": output,
        "usage": usage,
        "total_cost_usd": None,
        "_protocol": "agy_cli",
    }
    return envelope, output


# ---------------------------------------------------------------------------
# Codex CLI (`codex exec`) for GPT / OpenAI reasoning models
# ---------------------------------------------------------------------------


def render_codex_config_toml(endpoint: str, model: str, *, effort: str = "") -> str:
    """Render isolated ``$CODEX_HOME/config.toml`` routing to MB's configured gateway endpoint."""
    lines = [
        'model_provider = "mb_gateway"',
        f"model = {json.dumps(model)}",
    ]
    eff = (effort or "").strip().lower()
    if eff in _VALID_CLI_EFFORTS:
        lines.append(f"model_reasoning_effort = {json.dumps(eff)}")
    lines.extend(
        [
            "",
            "[model_providers.mb_gateway]",
            'name = "MB Gateway"',
            f"base_url = {json.dumps(normalize_openai_v1_base_url(endpoint))}",
            'env_key = "OPENAI_API_KEY"',
            'wire_api = "responses"',
            "",
        ]
    )
    return "\n".join(lines)


def build_codex_env(api_key: str, codex_home: Path, *, proxy_url: str = "") -> dict[str, str]:
    """Strict allowlist environment for isolated ``codex exec`` execution."""
    env = _base_child_env(proxy_url)
    env.update(
        {
            "OPENAI_API_KEY": api_key,
            "CODEX_HOME": str(codex_home),
        }
    )
    return env


def build_codex_command(
    executable: str,
    model: str,
    work_dir: Path,
    schema_path: Path,
    output_path: Path,
) -> list[str]:
    """Build headless read-only ``codex exec`` command (reads prompt from stdin)."""
    return [
        executable,
        "exec",
        "-m",
        model,
        "-s",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-rules",
        "-C",
        str(work_dir),
        "--output-schema",
        str(schema_path),
        "--color",
        "never",
        "--json",
        "-o",
        str(output_path),
        "-",
    ]


def parse_codex_output(
    raw_stdout: bytes,
    raw_stderr: bytes,
    output_path: Path,
    returncode: int,
    orig_schema: dict[str, Any],
    *,
    api_key: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse ``codex exec --json -o <file>`` JSONL telemetry + final schema output."""
    usage: dict[str, int] = {}
    last_error = ""
    last_agent_message = ""
    turns = 0

    for line in raw_stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type == "turn.completed":
            turns += 1
            raw_u = ev.get("usage")
            if isinstance(raw_u, dict):
                for key in ("input_tokens", "output_tokens"):
                    val = raw_u.get(key)
                    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                        usage[key] = usage.get(key, 0) + val
                cached = raw_u.get("cached_input_tokens")
                if cached is None:
                    cached = raw_u.get("cache_read_input_tokens")
                if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
                    usage["cache_read_input_tokens"] = (
                        usage.get("cache_read_input_tokens", 0) + cached
                    )
        elif ev_type in ("turn.failed", "error"):
            err_obj = ev.get("error")
            if isinstance(err_obj, dict):
                last_error = str(err_obj.get("message") or err_obj)
            elif err_obj:
                last_error = str(err_obj)
            elif ev.get("message"):
                last_error = str(ev["message"])
        elif ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    last_agent_message = txt

    failed_prov = {"usage": usage, "total_cost_usd": None} if usage else None

    if returncode != 0:
        detail = _redact_secret(
            last_error or raw_stderr.decode("utf-8", errors="replace").strip(), api_key
        )[:320]
        raise _make_agent_error(
            "AGENT_FAILED",
            f"codex CLI 退出失败（exit {returncode}）{': ' + detail if detail else ''}",
            failed_provenance=failed_prov,
        )

    raw_final = ""
    if output_path.is_file():
        raw_final = output_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_final:
        raw_final = last_agent_message.strip()

    try:
        parsed = _extract_json_dict(raw_final)
    except (ValueError, TypeError) as exc:
        raise _make_agent_error(
            "AGENT_INVALID_JSON",
            f"codex CLI 未返回合法 JSON 结构化结果: {_redact_secret(str(exc), api_key)}",
            failed_provenance=failed_prov,
        ) from None

    output = strip_optional_nulls(parsed, orig_schema)
    if not isinstance(output, dict):
        raise _make_agent_error(
            "AGENT_INVALID_JSON",
            "codex CLI 返回的结构化结果不是 JSON 对象",
            failed_provenance=failed_prov,
        )

    envelope = {
        "subtype": "success",
        "is_error": False,
        "protocol": "codex_cli",
        "turns": turns or 1,
        "structured_output": output,
        "usage": usage,
        "total_cost_usd": None,
        "_protocol": "codex_cli",
    }
    return envelope, output
