"""Multi-protocol HTTP sandboxed tool-loop runtime (stdlib only).

Supports:
- ``openai_responses``: OpenAI Responses API (``POST <base>/v1/responses``)
- ``openai_chat``: OpenAI Chat Completions API (``POST <base>/v1/chat/completions``)
- ``gemini_v1beta``: Google Gemini native SSE API (``POST <base>/v1beta/models/<model>:streamGenerateContent?alt=sse``)

Strictly enforces read-only sandbox access inside ``work_dir`` (Read / Grep / Glob)
with path-traversal and symlink-escape prevention, bounded output sizes, HTTP proxy
support (filtering unsupported ``socks*`` environment variables), and structured
usage accounting.
"""

from __future__ import annotations

import base64
import fnmatch
import http.client
import json
import math
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

DEFAULT_PROTOCOL = "auto"
ALLOWED_PROTOCOLS = (
    "auto",
    "anthropic_cli",
    "agy_cli",
    "codex_cli",
    "openai_responses",
    "openai_chat",
    "gemini_v1beta",
)
PROTOCOL_LABELS = {
    "auto": "自动配对（Claude→claude CLI，Gemini→agy CLI，GPT→codex CLI）",
    "anthropic_cli": "Claude CLI (claude -p)",
    "agy_cli": "Antigravity CLI (agy -p · Gemini)",
    "codex_cli": "Codex CLI (codex exec · GPT)",
    "openai_responses": "OpenAI Responses HTTP (/v1/responses)",
    "openai_chat": "OpenAI Chat HTTP (/v1/chat/completions)",
    "gemini_v1beta": "Google Gemini HTTP (/v1beta/...:streamGenerateContent)",
}
_CODEX_MODEL_RE = re.compile(r"^(?:gpt(?:[-.\d]|$)|o[134](?:[-.\d]|$)|codex)")

MAX_OUTPUT_BYTES = 4_000_000
MAX_ERROR_BODY_BYTES = 8_192
DEFAULT_MAX_TOOL_TURNS = 32
MAX_TOOL_OUTPUT_CHARS = 120_000
MAX_GREP_OUTPUT_CHARS = 32_000
MAX_GREP_LINE_CHARS = 500
MAX_GREP_RESULTS = 200
DEFAULT_GREP_RESULTS = 50
GREP_TIMEOUT_SECONDS = 5.0
MAX_GLOB_RESULTS = 200
DEFAULT_READ_LIMIT = 500
MAX_READ_LIMIT = 2000
MAX_IMAGE_BYTES = 10_000_000
MAX_IMAGES_PER_RUN = 12
TRANSPORT_MAX_RETRIES = 2
SSE_TTFB_TIMEOUT_SECONDS = 150.0
SSE_CHUNK_IDLE_TIMEOUT_SECONDS = 60.0
GEMINI_MAX_OUTPUT_TOKENS = 65536
GEMINI_HELIUM_MAX_OUTPUT_TOKENS = 262144
GEMINI_LEGACY_MAX_OUTPUT_TOKENS = 8192

_IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def normalize_protocol(protocol: str | None) -> str:
    """Normalize and validate an endpoint protocol value."""
    val = (protocol or "").strip().lower()
    if not val:
        return DEFAULT_PROTOCOL
    if val not in ALLOWED_PROTOCOLS:
        raise ValueError(f"不支持的请求协议: {protocol!r}，允许值为 {', '.join(ALLOWED_PROTOCOLS)}")
    return val


def _strip_gemini_model_prefix(model: str) -> str:
    """Normalize optional canonical Gemini resource prefix ``models/`` (case-insensitive)."""
    s = (model or "").strip()
    if s.lower().startswith("models/"):
        return s[7:]
    return s


def resolve_endpoint_protocol(protocol: str | None, model: str) -> str:
    """Resolve effective wire protocol; in ``auto`` mode, pair Claude->claude, Gemini->agy, GPT/o*->codex, others->Responses."""
    proto = normalize_protocol(protocol)
    if proto != "auto":
        return proto
    m_low = (model or "").strip().lower()
    if m_low.startswith("claude"):
        return "anthropic_cli"
    if _strip_gemini_model_prefix(model).lower().startswith("gemini"):
        return "agy_cli"
    if _CODEX_MODEL_RE.match(m_low):
        return "codex_cli"
    return "openai_responses"


def _make_agent_error(
    code: str, message: str, *, failed_provenance: dict | None = None
) -> Exception:
    from .agent import AgentExecutionError

    return AgentExecutionError(code, message, failed_provenance=failed_provenance)


def _redact_secret(text: str, api_key: str) -> str:
    cleaned = text
    if api_key and api_key in cleaned:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return cleaned


def _resolve_sandbox_path(work_dir: Path, raw_path: str) -> Path:
    """Resolve a path strictly inside ``work_dir``, blocking ``..`` and symlink escapes."""
    if not isinstance(raw_path, str):
        raise PermissionError("路径参数必须是字符串")
    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned:
        raise PermissionError("路径不能为空且不得包含空字符")

    root = work_dir.resolve(strict=True)
    candidate = Path(cleaned)
    joined = candidate if candidate.is_absolute() else (root / candidate)

    # Check lexical/parent components and full resolved target against sandbox root.
    try:
        resolved = joined.resolve(strict=False)
    except OSError as exc:
        raise PermissionError(f"无法解析路径: {exc}") from None

    if not resolved.is_relative_to(root):
        raise PermissionError("路径越界：仅允许访问只读沙箱工作目录内的文件")
    return resolved


def _is_within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve(strict=False).is_relative_to(root)
    except OSError:
        return False


def _is_probably_binary(path: Path) -> bool:
    if path.suffix.lower() in _IMAGE_MIME_BY_EXT:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(1024)
        return b"\x00" in chunk
    except OSError:
        return True


def _tool_read(
    work_dir: Path,
    args: dict[str, Any],
    *,
    images_loaded_so_far: int,
) -> tuple[str, tuple[str, str] | None]:
    raw_path = args.get("file_path") if "file_path" in args else args.get("path", "")
    try:
        target = _resolve_sandbox_path(work_dir, str(raw_path or ""))
    except PermissionError as exc:
        return f"Error: {exc}", None

    root = work_dir.resolve(strict=True)
    if not target.exists():
        return f"Error: 文件不存在: {raw_path}", None
    if target.is_dir():
        return f"Error: 目标是目录而非文件: {raw_path}", None

    rel = str(target.relative_to(root))
    mime = _IMAGE_MIME_BY_EXT.get(target.suffix.lower())
    if mime:
        if images_loaded_so_far >= MAX_IMAGES_PER_RUN:
            return (
                f"Error: 本次调用已达到单轮最多读取 {MAX_IMAGES_PER_RUN} 张图片的上限，"
                "请基于已读取的关键图表页与 fulltext.md 完成分析。",
                None,
            )
        size = target.stat().st_size
        if size > MAX_IMAGE_BYTES:
            return f"Error: 图片文件过大（{size} bytes > {MAX_IMAGE_BYTES} bytes）: {rel}", None
        data = target.read_bytes()
        b64 = base64.b64encode(data).decode("ascii")
        data_url = f"data:{mime};base64,{b64}"
        return (
            f"已读取图片 `{rel}`（{mime}, {size} bytes），图像内容已随附在下一条用户消息中供直接读图。",
            (rel, data_url),
        )

    try:
        offset = int(args.get("offset") or 1)
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(args.get("limit") or DEFAULT_READ_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_READ_LIMIT
    offset = max(1, offset)
    limit = max(1, min(MAX_READ_LIMIT, limit))

    text = target.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total_lines = len(lines)
    start_idx = offset - 1
    if start_idx >= total_lines and total_lines > 0:
        return f"[文件 `{rel}` 共 {total_lines} 行，offset={offset} 超出文件末尾]", None

    selected = lines[start_idx : start_idx + limit]
    out_lines: list[str] = []
    char_count = 0
    truncated = False
    for idx, line in enumerate(selected, start=offset):
        formatted = f"{idx:6d}\t{line}"
        if char_count + len(formatted) + 1 > MAX_TOOL_OUTPUT_CHARS:
            truncated = True
            break
        out_lines.append(formatted)
        char_count += len(formatted) + 1

    header = f"# File: {rel} (lines {offset}-{offset + len(out_lines) - 1} of {total_lines})"
    if total_lines == 0:
        return f"# File: {rel} (empty file)", None
    body = "\n".join(out_lines)
    if truncated or (start_idx + limit < total_lines):
        next_offset = offset + len(out_lines)
        body += f"\n...(已截断，总计 {total_lines} 行；如需后续内容可传 offset={next_offset})"
    return f"{header}\n{body}", None


def _tool_grep(work_dir: Path, args: dict[str, Any]) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return "Error: pattern 不能为空"
    flags = re.IGNORECASE if (args.get("case_insensitive") or args.get("-i")) else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        return f"Error: 无效正则表达式: {exc}"

    raw_path = args.get("path")
    root = work_dir.resolve(strict=True)
    if raw_path:
        try:
            search_root = _resolve_sandbox_path(work_dir, str(raw_path))
        except PermissionError as exc:
            return f"Error: {exc}"
    else:
        search_root = root

    if not search_root.exists():
        return f"Error: 路径不存在: {raw_path}"

    glob_filter = str(args.get("glob") or "").strip()
    try:
        max_results = int(args.get("max_results") or args.get("head_limit") or DEFAULT_GREP_RESULTS)
    except (TypeError, ValueError):
        max_results = DEFAULT_GREP_RESULTS
    max_results = max(1, min(MAX_GREP_RESULTS, max_results))

    files: list[Path] = []
    if search_root.is_file():
        files = [search_root]
    else:
        for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
            current = Path(dirpath)
            # Prune symlinks or anything outside root
            safe_dirs = []
            for d in sorted(dirnames):
                cand_dir = current / d
                if not cand_dir.is_symlink() and _is_within_root(cand_dir, root):
                    safe_dirs.append(d)
            dirnames[:] = safe_dirs
            for fname in sorted(filenames):
                cand = current / fname
                if cand.is_symlink() and not _is_within_root(cand, root):
                    continue
                if not _is_within_root(cand, root):
                    continue
                rel_str = str(cand.resolve(strict=False).relative_to(root))
                if glob_filter and not (
                    fnmatch.fnmatch(fname, glob_filter) or fnmatch.fnmatch(rel_str, glob_filter)
                ):
                    continue
                files.append(cand)

    deadline = time.monotonic() + GREP_TIMEOUT_SECONDS
    matches: list[str] = []
    char_count = 0
    timed_out = False
    truncated = False

    for fpath in files:
        if time.monotonic() > deadline:
            timed_out = True
            break
        if _is_probably_binary(fpath):
            continue
        rel = str(fpath.resolve(strict=False).relative_to(root))
        try:
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, raw_line in enumerate(fh, start=1):
                    if lineno % 256 == 0 and time.monotonic() > deadline:
                        timed_out = True
                        break
                    if regex.search(raw_line):
                        snippet = raw_line.rstrip("\r\n")
                        if len(snippet) > MAX_GREP_LINE_CHARS:
                            snippet = snippet[:MAX_GREP_LINE_CHARS] + "..."
                        entry = f"{rel}:{lineno}:{snippet}"
                        if char_count + len(entry) + 1 > MAX_GREP_OUTPUT_CHARS:
                            truncated = True
                            break
                        matches.append(entry)
                        char_count += len(entry) + 1
                        if len(matches) >= max_results:
                            truncated = True
                            break
        except OSError:
            continue
        if timed_out or truncated:
            break

    if not matches:
        return "（未找到匹配项）"
    suffix = ""
    if timed_out:
        suffix = "\n...(Grep 达到耗时上限，结果已截断)"
    elif truncated:
        suffix = f"\n...(已达到最多 {max_results} 条或输出体积上限，请缩小检索范围)"
    return "\n".join(matches) + suffix


def _tool_glob(work_dir: Path, args: dict[str, Any]) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return "Error: pattern 不能为空"
    clean_pattern = pattern.strip()
    if (
        clean_pattern.startswith("/")
        or ".." in Path(clean_pattern).parts
        or "\x00" in clean_pattern
    ):
        return "Error: 路径越界：Glob 模式不得包含绝对路径或 '..'"

    raw_path = args.get("path")
    root = work_dir.resolve(strict=True)
    if raw_path:
        try:
            base = _resolve_sandbox_path(work_dir, str(raw_path))
        except PermissionError as exc:
            return f"Error: {exc}"
    else:
        base = root

    if not base.exists() or not base.is_dir():
        return f"Error: 目录不存在: {raw_path or '.'}"

    results: list[str] = []
    truncated = False
    try:
        for match in sorted(base.glob(clean_pattern)):
            if not _is_within_root(match, root):
                continue
            resolved = match.resolve(strict=False)
            if not resolved.exists():
                continue
            rel = str(resolved.relative_to(root))
            if rel not in results:
                results.append(rel)
                if len(results) >= MAX_GLOB_RESULTS:
                    truncated = True
                    break
    except (OSError, ValueError) as exc:
        return f"Error: Glob 执行失败: {exc}"

    if not results:
        return "（未匹配到任何文件）"
    out = "\n".join(results)
    if truncated:
        out += f"\n...(结果超过 {MAX_GLOB_RESULTS} 条上限已截断)"
    return out


def execute_sandbox_tool(
    work_dir: Path,
    allowed_tools: list[str] | tuple[str, ...],
    tool_name: str,
    arguments: dict[str, Any],
    *,
    images_loaded_so_far: int = 0,
) -> tuple[str, tuple[str, str] | None]:
    """Execute one allowlisted read-only sandbox tool call."""
    if tool_name not in allowed_tools:
        return (
            f"Error: 禁止调用未授权工具 {tool_name!r}，只读沙箱仅允许 {list(allowed_tools)}",
            None,
        )
    if tool_name == "Read":
        return _tool_read(work_dir, arguments, images_loaded_so_far=images_loaded_so_far)
    if tool_name == "Grep":
        return _tool_grep(work_dir, arguments), None
    if tool_name == "Glob":
        return _tool_glob(work_dir, arguments), None
    return f"Error: 未知只读工具 {tool_name!r}", None


def _gemini_tool_parameters(schema: Any) -> Any:
    """Recursively strip ``additionalProperties`` for strict Gemini functionDeclarations compatibility."""
    if isinstance(schema, dict):
        return {
            k: _gemini_tool_parameters(v) for k, v in schema.items() if k != "additionalProperties"
        }
    if isinstance(schema, list):
        return [_gemini_tool_parameters(item) for item in schema]
    return schema


def _build_tool_definitions(tools: list[str], *, wire_format: str) -> list[dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {
        "Read": {
            "name": "Read",
            "description": (
                "读取只读沙箱目录内的文本文件（按行号分页）或图片文件（.png/.jpg/.webp，"
                "加载后供直接读图）。路径相对于工作目录，如 `source/fulltext.md` 或 `source/page_images/page-001.png`。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "相对沙箱目录的文件路径，例如 source/fulltext.md",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "可选，文本起始行号（1-based，默认 1）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "可选，最多读取行数（默认 500，上限 2000）",
                    },
                },
                "required": ["file_path"],
                "additionalProperties": False,
            },
        },
        "Grep": {
            "name": "Grep",
            "description": "在只读沙箱文本文件中按正则表达式检索匹配行，返回 `相对路径:行号:行内容`。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Python 正则表达式"},
                    "path": {
                        "type": "string",
                        "description": "可选，限定搜索的相对文件或目录路径（默认整个沙箱）",
                    },
                    "glob": {
                        "type": "string",
                        "description": "可选，文件名通配过滤（如 *.tsv 或 *.md）",
                    },
                    "case_insensitive": {
                        "type": "boolean",
                        "description": "可选，是否忽略大小写",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "可选，最多返回匹配条数（默认 50，上限 200）",
                    },
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
        "Glob": {
            "name": "Glob",
            "description": "在只读沙箱目录内按通配符查找文件列表（如 `source/**/*` 或 `source/materials/*.json`）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "相对通配符模式"},
                    "path": {"type": "string", "description": "可选，相对起始子目录"},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
    }
    if wire_format == "gemini_v1beta":
        decls: list[dict[str, Any]] = []
        for name in tools:
            spec = specs.get(name)
            if not spec:
                continue
            decls.append(
                {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": _gemini_tool_parameters(spec["parameters"]),
                }
            )
        return [{"functionDeclarations": decls}] if decls else []
    defs: list[dict[str, Any]] = []
    for name in tools:
        spec = specs.get(name)
        if not spec:
            continue
        if wire_format == "openai_responses":
            defs.append({"type": "function", **spec})
        else:
            defs.append({"type": "function", "function": spec})
    return defs


def _build_proxy_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    explicit = (proxy_url or "").strip()
    if explicit:
        proxies = {"http": explicit, "https": explicit}
    else:
        # Filter out unsupported socks* env vars so stdlib urllib never fails on SOCKS proxies.
        proxies = {}
        for proto, env_keys in (
            ("http", ("http_proxy", "HTTP_PROXY")),
            ("https", ("https_proxy", "HTTPS_PROXY")),
        ):
            for key in env_keys:
                val = (os.environ.get(key) or "").strip()
                if val and val.lower().startswith(("http://", "https://")):
                    proxies[proto] = val
                    break
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


def _resolve_api_url(endpoint: str, protocol: str, *, model: str = "") -> str:
    base = endpoint.strip().rstrip("/")
    if protocol == "gemini_v1beta":
        if base.endswith("/v1beta"):
            v1beta_base = base
        elif base.endswith("/v1"):
            v1beta_base = f"{base[:-3]}/v1beta"
        else:
            v1beta_base = f"{base}/v1beta"
        clean_model = _strip_gemini_model_prefix(model)
        encoded_model = urllib.parse.quote(clean_model, safe="-._:")
        return f"{v1beta_base}/models/{encoded_model}:streamGenerateContent?alt=sse"
    suffix = "/responses" if protocol == "openai_responses" else "/chat/completions"
    if base.endswith("/v1"):
        return f"{base}{suffix}"
    return f"{base}/v1{suffix}"


def _extract_http_error_detail(raw_bytes: bytes, api_key: str) -> str:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    parts = [
                        str(err.get("code") or "").strip(),
                        str(err.get("type") or err.get("status") or "").strip(),
                        str(err.get("message") or "").strip(),
                    ]
                    joined = " / ".join(p for p in parts if p)
                    if joined:
                        return _redact_secret(joined, api_key)[:360]
                if isinstance(err, str) and err.strip():
                    return _redact_secret(err.strip(), api_key)[:360]
                msg = parsed.get("message")
                if isinstance(msg, str) and msg.strip():
                    return _redact_secret(msg.strip(), api_key)[:360]
        except ValueError:
            pass
    return _redact_secret(text, api_key)[:360]


def _is_transient_transport_error(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            ssl.SSLError,
            ConnectionResetError,
            BrokenPipeError,
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
        ),
    ):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(
            reason,
            (
                ssl.SSLError,
                ConnectionResetError,
                BrokenPipeError,
                http.client.RemoteDisconnected,
                http.client.IncompleteRead,
            ),
        ):
            return True
        msg = str(reason).lower()
        return any(
            tok in msg
            for tok in (
                "unexpected_eof",
                "eof occurred",
                "connection reset",
                "remote end closed",
                "broken pipe",
            )
        )
    return False


def _is_coalesceable_gemini_text_part(part: dict[str, Any]) -> bool:
    return isinstance(part.get("text"), str) and set(part.keys()) <= {"text", "thought"}


def _merge_gemini_sse_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate Gemini ``:streamGenerateContent?alt=sse`` chunks into one canonical response dict."""
    merged: dict[str, Any] = {}
    merged_parts: list[dict[str, Any]] = []
    saw_candidate = False
    saw_parts = False
    finish_reason = ""
    finish_message = ""
    last_usage: dict[str, Any] | None = None
    last_prompt_fb: dict[str, Any] | None = None
    last_error: Any = None
    last_cost: Any = None

    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("error"):
            last_error = ev["error"]
        pf = ev.get("promptFeedback")
        if isinstance(pf, dict) and pf:
            last_prompt_fb = pf
        um = ev.get("usageMetadata")
        if isinstance(um, dict) and um:
            last_usage = um
        if ev.get("cost") is not None:
            last_cost = ev["cost"]

        candidates = ev.get("candidates")
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
            saw_candidate = True
            cand0 = candidates[0]
            fr = str(cand0.get("finishReason") or "").strip()
            if fr:
                finish_reason = fr
            fm = str(cand0.get("finishMessage") or "").strip()
            if fm:
                finish_message = fm
            content = cand0.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            if isinstance(parts, list):
                saw_parts = True
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    # Drop trailing empty plain text part when earlier parts already exist.
                    if merged_parts and part.get("text") == "" and set(part.keys()) == {"text"}:
                        continue
                    if (
                        merged_parts
                        and _is_coalesceable_gemini_text_part(merged_parts[-1])
                        and _is_coalesceable_gemini_text_part(part)
                        and bool(merged_parts[-1].get("thought")) == bool(part.get("thought"))
                    ):
                        merged_parts[-1] = {
                            **merged_parts[-1],
                            "text": merged_parts[-1]["text"] + part["text"],
                        }
                    else:
                        merged_parts.append(part)

    if last_error is not None:
        merged["error"] = last_error
    if last_prompt_fb is not None:
        merged["promptFeedback"] = last_prompt_fb
    if last_usage is not None:
        merged["usageMetadata"] = last_usage
    if last_cost is not None:
        merged["cost"] = last_cost
    if saw_candidate:
        cand_out: dict[str, Any] = {}
        if saw_parts:
            cand_out["content"] = {"role": "model", "parts": merged_parts}
        if finish_reason:
            cand_out["finishReason"] = finish_reason
        if finish_message:
            cand_out["finishMessage"] = finish_message
        merged["candidates"] = [cand_out]
    return merged


def _gemini_max_output_tokens(clean_model_lower: str) -> int:
    """Return model-safe maxOutputTokens (8192 for Gemini 1.x/2.0, 262144 for Gemini Helium, 65536 otherwise)."""
    if clean_model_lower.startswith(("gemini-1.", "gemini-2.0")):
        return GEMINI_LEGACY_MAX_OUTPUT_TOKENS
    if "helium" in clean_model_lower:
        return GEMINI_HELIUM_MAX_OUTPUT_TOKENS
    return GEMINI_MAX_OUTPUT_TOKENS


def _is_truncated_gemini_sse(merged: dict[str, Any]) -> bool:
    """Return True when an SSE response ended before any terminal finishReason/error/blocking promptFeedback."""
    if merged.get("error"):
        return False
    prompt_fb = merged.get("promptFeedback")
    if isinstance(prompt_fb, dict) and (
        str(prompt_fb.get("blockReason") or "").strip()
        or str(prompt_fb.get("blockReasonMessage") or "").strip()
    ):
        return False
    candidates = merged.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return True
    return not str(candidates[0].get("finishReason") or "").strip()


def _parse_sse_json_events(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Parse ``text/event-stream`` payload into a list of JSON event objects."""
    events: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return
        parsed = json.loads(joined)
        if not isinstance(parsed, dict):
            raise ValueError("SSE 事件顶层不是 JSON 对象")
        events.append(parsed)

    # Split strictly on WHATWG SSE line endings (CRLF/LF/CR), not str.splitlines() which breaks on U+2028/U+2029.
    text = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line:
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
    _flush()
    return events


def _set_resp_socket_timeout(resp: Any, timeout_sec: float) -> None:
    """Best-effort per-chunk socket timeout for SSE streams; no-op on non-socket mocks."""
    raw_fp = getattr(resp, "fp", None)
    raw_stream = getattr(raw_fp, "raw", None)
    sock = getattr(raw_stream, "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(timeout_sec)
        except OSError:
            pass


def _read_http_body_bounded(
    resp: Any,
    *,
    deadline: float,
    timeout_total: float,
    failed_provenance: dict | None,
    stream_lines: bool,
) -> bytes:
    """Read HTTP body (streaming line-by-line when SSE) enforcing size & deadline caps."""
    if not stream_lines or not hasattr(resp, "readline"):
        return resp.read(MAX_OUTPUT_BYTES + 1)

    chunks: list[bytes] = []
    total = 0
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise _make_agent_error(
                "AGENT_TIMEOUT",
                f"Agent 执行超时（>{timeout_total:g}s）",
                failed_provenance=failed_provenance,
            )
        _set_resp_socket_timeout(resp, min(SSE_CHUNK_IDLE_TIMEOUT_SECONDS, max(1.0, rem)))
        line = resp.readline(65536)
        if not line:
            break
        total += len(line)
        if total > MAX_OUTPUT_BYTES:
            raise _make_agent_error(
                "AGENT_OUTPUT_LIMIT",
                "Agent 响应超过 4 MB 安全限额",
                failed_provenance=failed_provenance,
            )
        chunks.append(line)
    return b"".join(chunks)


def _post_json(
    opener: urllib.request.OpenerDirector,
    url: str,
    payload: dict[str, Any],
    *,
    api_key: str,
    deadline: float,
    timeout_total: float,
    failed_provenance: dict | None,
    auth_mode: str = "bearer",
    accept_sse: bool = False,
    on_retry_body: Callable[[dict[str, Any]], None] | None = None,
    failed_provenance_fn: Callable[[], dict | None] | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    last_exc: Exception | None = None

    def _current_failed_prov() -> dict | None:
        return failed_provenance_fn() if failed_provenance_fn is not None else failed_provenance

    for attempt in range(TRANSPORT_MAX_RETRIES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _make_agent_error(
                "AGENT_TIMEOUT",
                f"Agent 执行超时（>{timeout_total:g}s）",
                failed_provenance=_current_failed_prov(),
            )
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json" if accept_sse else "application/json",
            "User-Agent": "MaterialBrain/0.1",
            "Connection": "close",
        }
        if auth_mode == "x-goog-api-key":
            headers["x-goog-api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST",
        )
        content_type = ""
        open_timeout = min(remaining, SSE_TTFB_TIMEOUT_SECONDS) if accept_sse else remaining
        try:
            with opener.open(req, timeout=max(1.0, open_timeout)) as resp:
                resp_headers = getattr(resp, "headers", None)
                if resp_headers is not None and hasattr(resp_headers, "get"):
                    content_type = str(resp_headers.get("Content-Type") or "").lower()
                raw = _read_http_body_bounded(
                    resp,
                    deadline=deadline,
                    timeout_total=timeout_total,
                    failed_provenance=_current_failed_prov(),
                    stream_lines=accept_sse,
                )
        except urllib.error.HTTPError as exc:
            try:
                err_bytes = exc.read(MAX_ERROR_BODY_BYTES)
            except Exception:
                err_bytes = b""
            detail = _extract_http_error_detail(err_bytes, api_key)
            code = int(exc.code)
            raise _make_agent_error(
                "AGENT_FAILED",
                f"HTTP {code}{': ' + detail if detail else ''}",
                failed_provenance=_current_failed_prov(),
            ) from None
        except TimeoutError as exc:
            last_exc = exc
            if accept_sse and attempt < TRANSPORT_MAX_RETRIES:
                backoff = min(1.5, 0.5 * (attempt + 1))
                if deadline - time.monotonic() > backoff + 2.0:
                    time.sleep(backoff)
                    continue
            timeout_msg = (
                f"Gemini SSE 流首包/空闲超时（已重试 {TRANSPORT_MAX_RETRIES} 次）"
                if accept_sse and deadline - time.monotonic() > 0
                else f"Agent 执行超时（>{timeout_total:g}s）"
            )
            raise _make_agent_error(
                "AGENT_TIMEOUT",
                timeout_msg,
                failed_provenance=_current_failed_prov(),
            ) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                last_exc = exc
                if accept_sse and attempt < TRANSPORT_MAX_RETRIES:
                    backoff = min(1.5, 0.5 * (attempt + 1))
                    if deadline - time.monotonic() > backoff + 2.0:
                        time.sleep(backoff)
                        continue
                timeout_msg = (
                    f"Gemini SSE 流首包/空闲超时（已重试 {TRANSPORT_MAX_RETRIES} 次）"
                    if accept_sse and deadline - time.monotonic() > 0
                    else f"Agent 执行超时（>{timeout_total:g}s）"
                )
                raise _make_agent_error(
                    "AGENT_TIMEOUT",
                    timeout_msg,
                    failed_provenance=_current_failed_prov(),
                ) from None
            last_exc = exc
            if _is_transient_transport_error(exc) and attempt < TRANSPORT_MAX_RETRIES:
                backoff = min(1.5, 0.5 * (attempt + 1))
                if deadline - time.monotonic() > backoff + 2.0:
                    time.sleep(backoff)
                    continue
            raise _make_agent_error(
                "AGENT_FAILED",
                f"网络请求失败: {_redact_secret(str(exc.reason or exc), api_key)[:320]}",
                failed_provenance=_current_failed_prov(),
            ) from None
        except Exception as exc:
            if exc.__class__.__name__ == "AgentExecutionError":
                raise
            last_exc = exc
            if _is_transient_transport_error(exc) and attempt < TRANSPORT_MAX_RETRIES:
                backoff = min(1.5, 0.5 * (attempt + 1))
                if deadline - time.monotonic() > backoff + 2.0:
                    time.sleep(backoff)
                    continue
            raise _make_agent_error(
                "AGENT_FAILED",
                f"网络传输异常: {_redact_secret(str(exc), api_key)[:320]}",
                failed_provenance=_current_failed_prov(),
            ) from None

        if len(raw) > MAX_OUTPUT_BYTES:
            raise _make_agent_error(
                "AGENT_OUTPUT_LIMIT",
                "Agent 响应超过 4 MB 安全限额",
                failed_provenance=_current_failed_prov(),
            )

        stripped_prefix = raw.lstrip()[:16]
        is_sse = accept_sse and (
            "text/event-stream" in content_type
            or stripped_prefix.startswith((b"data:", b"event:", b":"))
        )
        if is_sse:
            try:
                events = _parse_sse_json_events(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise _make_agent_error(
                    "AGENT_INVALID_JSON",
                    f"Gemini SSE 流返回非合法 JSON: {exc}",
                    failed_provenance=_current_failed_prov(),
                ) from None
            if not events:
                raise _make_agent_error(
                    "AGENT_INVALID_JSON",
                    "Gemini SSE 流未返回任何数据事件",
                    failed_provenance=_current_failed_prov(),
                )
            merged = _merge_gemini_sse_events(events)
            if _is_truncated_gemini_sse(merged):
                if on_retry_body is not None:
                    on_retry_body(merged)
                last_exc = RuntimeError("Gemini SSE 流提前中断（未收到 finishReason）")
                if attempt < TRANSPORT_MAX_RETRIES:
                    backoff = min(1.5, 0.5 * (attempt + 1))
                    if deadline - time.monotonic() > backoff + 2.0:
                        time.sleep(backoff)
                        continue
                raise _make_agent_error(
                    "AGENT_FAILED",
                    "Gemini SSE 流提前中断（未收到 finishReason）",
                    failed_provenance=_current_failed_prov(),
                )
            return merged

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise _make_agent_error(
                "AGENT_INVALID_JSON",
                f"模型接口返回非合法 JSON: {exc}",
                failed_provenance=_current_failed_prov(),
            ) from None
        if not isinstance(parsed, dict):
            raise _make_agent_error(
                "AGENT_INVALID_JSON",
                "模型接口返回的 JSON 顶层不是对象",
                failed_provenance=_current_failed_prov(),
            )
        return parsed

    raise _make_agent_error(
        "AGENT_FAILED",
        f"网络请求失败: {_redact_secret(str(last_exc), api_key)[:320]}",
        failed_provenance=_current_failed_prov(),
    )


def _accumulate_responses_usage(acc: dict[str, int], raw_usage: Any) -> None:
    if not isinstance(raw_usage, dict):
        return
    for key in ("input_tokens", "output_tokens"):
        val = raw_usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            acc[key] = acc.get(key, 0) + val
    details = raw_usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
            acc["cache_read_input_tokens"] = acc.get("cache_read_input_tokens", 0) + cached
        cache_write = details.get("cache_write_tokens")
        if isinstance(cache_write, int) and not isinstance(cache_write, bool) and cache_write > 0:
            acc["cache_creation_input_tokens"] = (
                acc.get("cache_creation_input_tokens", 0) + cache_write
            )


def _accumulate_chat_usage(acc: dict[str, int], raw_usage: Any) -> None:
    if not isinstance(raw_usage, dict):
        return
    in_tok = raw_usage.get("prompt_tokens")
    if not isinstance(in_tok, int) or isinstance(in_tok, bool):
        in_tok = raw_usage.get("input_tokens")
    if isinstance(in_tok, int) and not isinstance(in_tok, bool):
        acc["input_tokens"] = acc.get("input_tokens", 0) + in_tok

    out_tok = raw_usage.get("completion_tokens")
    if not isinstance(out_tok, int) or isinstance(out_tok, bool):
        out_tok = raw_usage.get("output_tokens")
    if isinstance(out_tok, int) and not isinstance(out_tok, bool):
        acc["output_tokens"] = acc.get("output_tokens", 0) + out_tok

    details = raw_usage.get("prompt_tokens_details") or raw_usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
            acc["cache_read_input_tokens"] = acc.get("cache_read_input_tokens", 0) + cached


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any] | None, str]:
    if isinstance(raw_args, dict):
        return raw_args, ""
    if not isinstance(raw_args, str) or not raw_args.strip():
        return {}, ""
    try:
        parsed = json.loads(raw_args)
    except ValueError as exc:
        return None, f"Error: 工具参数 JSON 解析失败: {exc}"
    if not isinstance(parsed, dict):
        return None, "Error: 工具参数必须是 JSON 对象"
    return parsed, ""


def _parse_structured_json_text(raw_text: str) -> dict[str, Any]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise TypeError("expected dict output")
    return parsed


def _build_instructions(system_prompt: str, tools: list[str]) -> str:
    parts: list[str] = []
    if system_prompt.strip():
        parts.append(system_prompt.strip())
    if tools:
        parts.append(
            "你运行在严格只读的材料科学沙箱目录中，仅可调用授权的只读工具"
            f"（{', '.join(tools)}）访问相对路径下的沙箱文件（如 `source/fulltext.md`、"
            "`source/metadata.json`）。完成必要检索后，直接输出严格符合 JSON Schema 的单一 JSON 对象。"
        )
    parts.append(
        "输出严格符合 JSON Schema 的紧凑单行 JSON（禁止多余缩进与换行），并省略未观测到的可选空字段以节省输出空间。"
    )
    return "\n\n".join(parts)


def _responses_text_format(schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(schema, dict) and "properties" in schema:
        # Note: OpenAI strict=true rejects schemas with optional properties (e.g. THREE_LAYER_SCHEMA
        # has optional source_meta / figure / process_route / material_family), so strict=False is required.
        return {
            "type": "json_schema",
            "name": "material_brain_output",
            "strict": False,
            "schema": schema,
        }
    return {"type": "json_object"}


def _chat_response_format(schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(schema, dict) and "properties" in schema:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "material_brain_output",
                "strict": False,
                "schema": schema,
            },
        }
    return {"type": "json_object"}


def _extract_responses_text(body: dict[str, Any]) -> str:
    texts: list[str] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("output_text", "text") and isinstance(block.get("text"), str):
                texts.append(block["text"])
    if texts:
        return "".join(texts)
    top = body.get("output_text")
    return top if isinstance(top, str) else ""


def _extract_chat_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


def _accumulate_usage_cost(cost_acc: list[float], body: Any) -> None:
    if not isinstance(body, dict):
        return
    usage = body.get("usage")
    val = usage.get("cost") if isinstance(usage, dict) else None
    if val is None:
        usage_meta = body.get("usageMetadata")
        val = usage_meta.get("cost") if isinstance(usage_meta, dict) else None
    if val is None:
        val = body.get("cost")
    if (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
        and val >= 0
    ):
        cost_acc.append(float(val))


def _accumulate_gemini_usage(acc: dict[str, int], usage_meta: Any) -> None:
    if not isinstance(usage_meta, dict):
        return
    prompt_toks = usage_meta.get("promptTokenCount")
    if isinstance(prompt_toks, int) and not isinstance(prompt_toks, bool):
        acc["input_tokens"] = acc.get("input_tokens", 0) + prompt_toks
    out_toks = 0
    for k in ("candidatesTokenCount", "thoughtsTokenCount"):
        v = usage_meta.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out_toks += v
    if out_toks > 0:
        acc["output_tokens"] = acc.get("output_tokens", 0) + out_toks
    cached = usage_meta.get("cachedContentTokenCount")
    if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
        acc["cache_read_input_tokens"] = acc.get("cache_read_input_tokens", 0) + cached


def _extract_gemini_text(parts: list[Any]) -> str:
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought"):
            texts.append(part["text"])
    return "".join(texts)


def _parse_data_url(data_url: str) -> tuple[str, str] | None:
    if not isinstance(data_url, str) or not data_url.startswith("data:") or "," not in data_url:
        return None
    header, b64_data = data_url.split(",", 1)
    mime = header[5:].split(";", 1)[0].strip() or "image/png"
    return mime, b64_data


def _sum_usage_cost(cost_acc: list[float]) -> float | None:
    return round(sum(cost_acc), 6) if cost_acc else None


def _failed_prov(usage: dict[str, int], total_cost_usd: float | None = None) -> dict | None:
    if not usage and total_cost_usd is None:
        return None
    return {"usage": dict(usage), "total_cost_usd": total_cost_usd}


def invoke_openai_sandbox_endpoint(
    final_prompt_builder: Callable[[Path], str],
    schema: dict,
    sandbox_setup: Callable[[Path], None],
    *,
    protocol: str,
    model: str,
    endpoint: str,
    api_key: str,
    proxy_url: str,
    timeout: float,
    budget: float,
    tools: list[str],
    effort: str,
    system_prompt: str,
    max_turns: int = DEFAULT_MAX_TOOL_TURNS,
    opener_factory: Callable[[str], urllib.request.OpenerDirector] | None = None,
) -> tuple[dict, dict, str, str, str, int]:
    """Execute one OpenAI Responses, Chat Completions, or Gemini v1beta run inside a 0700 read-only sandbox."""
    del budget  # HTTP endpoints do not accept CLI-side max-budget flags.
    wire_protocol = normalize_protocol(protocol)
    if wire_protocol not in ("openai_responses", "openai_chat", "gemini_v1beta"):
        raise _make_agent_error("AGENT_CONFIG", f"无效 HTTP 协议: {wire_protocol!r}")

    execution_id = str(uuid4())
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()
    deadline = started + float(timeout)
    url = _resolve_api_url(endpoint, wire_protocol, model=model)
    opener = opener_factory(proxy_url) if opener_factory else _build_proxy_opener(proxy_url)
    tool_defs = _build_tool_definitions(tools, wire_format=wire_protocol)
    instructions = _build_instructions(system_prompt, tools)
    usage_acc: dict[str, int] = {}
    cost_acc: list[float] = []
    turns_used = 0

    with tempfile.TemporaryDirectory(prefix="mb-agent-sandbox-") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o700)
        work_dir = root / "workspace"
        work_dir.mkdir(mode=0o755)
        sandbox_setup(work_dir)
        img_dir = work_dir / "source" / "page_images"
        page_image_count = len(list(img_dir.glob("*.png"))) if img_dir.is_dir() else 0
        final_prompt = final_prompt_builder(work_dir)

        images_loaded = 0
        raw_output_text = ""
        gemini_finish_reason = ""
        gemini_finish_message = ""

        if wire_protocol == "openai_responses":
            input_items: list[dict[str, Any]] = [
                {"role": "user", "content": [{"type": "input_text", "text": final_prompt}]}
            ]
            for turn_no in range(1, max_turns + 1):
                turns_used = turn_no
                payload: dict[str, Any] = {
                    "model": model,
                    "input": input_items,
                    "text": {"format": _responses_text_format(schema)},
                }
                if instructions:
                    payload["instructions"] = instructions
                if tool_defs:
                    payload["tools"] = tool_defs
                if effort in ("low", "medium", "high"):
                    payload["reasoning"] = {"effort": effort}

                body = _post_json(
                    opener,
                    url,
                    payload,
                    api_key=api_key,
                    deadline=deadline,
                    timeout_total=float(timeout),
                    failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                )
                _accumulate_responses_usage(usage_acc, body.get("usage"))
                _accumulate_usage_cost(cost_acc, body)

                if body.get("error"):
                    err_detail = _redact_secret(str(body["error"]), api_key)[:320]
                    raise _make_agent_error(
                        "AGENT_FAILED",
                        f"Responses API 错误: {err_detail}",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                if body.get("status") == "failed":
                    raise _make_agent_error(
                        "AGENT_FAILED",
                        "Responses API 返回 failed 状态",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )

                output_items = body.get("output") if isinstance(body.get("output"), list) else []
                function_calls = [
                    item
                    for item in output_items
                    if isinstance(item, dict) and item.get("type") == "function_call"
                ]

                if not function_calls:
                    raw_output_text = _extract_responses_text(body)
                    break

                if turn_no >= max_turns:
                    raise _make_agent_error(
                        "AGENT_MAX_TURNS",
                        f"Agent 工具调用超过最大轮次限制（{max_turns} 轮）",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )

                # Echo clean function_call items, then emit all matching function_call_output items
                # before attaching any loaded images in a follow-up user message.
                pending_images: list[tuple[str, str]] = []
                tool_outputs: list[dict[str, Any]] = []
                for fc in function_calls:
                    call_id = str(fc.get("call_id") or fc.get("id") or f"call_{uuid4().hex[:8]}")
                    tool_name = str(fc.get("name") or "")
                    raw_args = fc.get("arguments")
                    args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": tool_name,
                            "arguments": args_str,
                        }
                    )
                    parsed_args, arg_err = _parse_tool_arguments(raw_args)
                    if arg_err or parsed_args is None:
                        result_text, img_item = arg_err, None
                    else:
                        result_text, img_item = execute_sandbox_tool(
                            work_dir,
                            tools,
                            tool_name,
                            parsed_args,
                            images_loaded_so_far=images_loaded,
                        )
                    if img_item is not None:
                        images_loaded += 1
                        pending_images.append(img_item)
                    tool_outputs.append(
                        {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": result_text,
                        }
                    )

                input_items.extend(tool_outputs)
                if pending_images:
                    img_content: list[dict[str, Any]] = []
                    for rel_path, data_url in pending_images:
                        img_content.append(
                            {"type": "input_text", "text": f"沙箱图片 `{rel_path}` 内容如下："}
                        )
                        img_content.append({"type": "input_image", "image_url": data_url})
                    input_items.append({"role": "user", "content": img_content})
        elif wire_protocol == "openai_chat":
            messages: list[dict[str, Any]] = []
            if instructions:
                messages.append({"role": "system", "content": instructions})
            messages.append({"role": "user", "content": final_prompt})

            for turn_no in range(1, max_turns + 1):
                turns_used = turn_no
                payload = {
                    "model": model,
                    "messages": messages,
                    "response_format": _chat_response_format(schema),
                }
                if tool_defs:
                    payload["tools"] = tool_defs
                if effort in ("low", "medium", "high"):
                    payload["reasoning_effort"] = effort

                body = _post_json(
                    opener,
                    url,
                    payload,
                    api_key=api_key,
                    deadline=deadline,
                    timeout_total=float(timeout),
                    failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                )
                _accumulate_chat_usage(usage_acc, body.get("usage"))
                _accumulate_usage_cost(cost_acc, body)

                if body.get("error"):
                    err_detail = _redact_secret(str(body["error"]), api_key)[:320]
                    raise _make_agent_error(
                        "AGENT_FAILED",
                        f"Chat Completions API 错误: {err_detail}",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                choices = body.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    raise _make_agent_error(
                        "AGENT_INVALID_JSON",
                        "Chat Completions 响应缺少 choices",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                message = choices[0].get("message")
                if not isinstance(message, dict):
                    raise _make_agent_error(
                        "AGENT_INVALID_JSON",
                        "Chat Completions 响应缺少 message",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                tool_calls = message.get("tool_calls")
                if not isinstance(tool_calls, list) or not tool_calls:
                    raw_output_text = _extract_chat_text(message)
                    break

                if turn_no >= max_turns:
                    raise _make_agent_error(
                        "AGENT_MAX_TURNS",
                        f"Agent 工具调用超过最大轮次限制（{max_turns} 轮）",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )

                messages.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        "tool_calls": tool_calls,
                    }
                )
                pending_images = []
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = str(tc.get("id") or f"call_{uuid4().hex[:8]}")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tool_name = str(fn.get("name") or "")
                    parsed_args, arg_err = _parse_tool_arguments(fn.get("arguments"))
                    if arg_err or parsed_args is None:
                        result_text, img_item = arg_err, None
                    else:
                        result_text, img_item = execute_sandbox_tool(
                            work_dir,
                            tools,
                            tool_name,
                            parsed_args,
                            images_loaded_so_far=images_loaded,
                        )
                    if img_item is not None:
                        images_loaded += 1
                        pending_images.append(img_item)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": result_text,
                        }
                    )

                if pending_images:
                    img_parts: list[dict[str, Any]] = []
                    for rel_path, data_url in pending_images:
                        img_parts.append(
                            {"type": "text", "text": f"沙箱图片 `{rel_path}` 内容如下："}
                        )
                        img_parts.append({"type": "image_url", "image_url": {"url": data_url}})
                    messages.append({"role": "user", "content": img_parts})
        elif wire_protocol == "gemini_v1beta":
            contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": final_prompt}]}]
            clean_gemini_model = _strip_gemini_model_prefix(model).lower()
            gen_cfg: dict[str, Any] = {
                "responseMimeType": "application/json",
                "maxOutputTokens": _gemini_max_output_tokens(clean_gemini_model),
            }
            if isinstance(schema, dict) and "properties" in schema:
                gen_cfg["responseJsonSchema"] = schema
            # thinkingLevel is supported on Gemini 3+/4+ (Gemini 2.5 uses thinkingBudget).
            if effort in ("low", "medium", "high") and not clean_gemini_model.startswith(
                "gemini-2.5"
            ):
                gen_cfg["thinkingConfig"] = {"thinkingLevel": effort.upper()}

            for turn_no in range(1, max_turns + 1):
                turns_used = turn_no
                payload = {
                    "contents": contents,
                    "generationConfig": gen_cfg,
                }
                if instructions:
                    payload["systemInstruction"] = {"parts": [{"text": instructions}]}
                if tool_defs:
                    payload["tools"] = tool_defs

                def _record_retry_body(partial_body: dict[str, Any]) -> None:
                    _accumulate_gemini_usage(usage_acc, partial_body.get("usageMetadata"))
                    _accumulate_usage_cost(cost_acc, partial_body)

                body = _post_json(
                    opener,
                    url,
                    payload,
                    api_key=api_key,
                    deadline=deadline,
                    timeout_total=float(timeout),
                    failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    auth_mode="x-goog-api-key",
                    accept_sse=True,
                    on_retry_body=_record_retry_body,
                    failed_provenance_fn=lambda: _failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                )
                _accumulate_gemini_usage(usage_acc, body.get("usageMetadata"))
                _accumulate_usage_cost(cost_acc, body)

                if body.get("error"):
                    err_detail = _redact_secret(str(body["error"]), api_key)[:320]
                    raise _make_agent_error(
                        "AGENT_FAILED",
                        f"Gemini API 错误: {err_detail}",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                candidates = body.get("candidates")
                if (
                    not isinstance(candidates, list)
                    or not candidates
                    or not isinstance(candidates[0], dict)
                ):
                    fb_detail = ""
                    prompt_fb = body.get("promptFeedback")
                    if isinstance(prompt_fb, dict):
                        block_reason = str(prompt_fb.get("blockReason") or "").strip()
                        block_msg = str(prompt_fb.get("blockReasonMessage") or "").strip()
                        if block_reason or block_msg:
                            parts_fb = []
                            if block_reason:
                                parts_fb.append(f"blockReason={block_reason}")
                            if block_msg:
                                parts_fb.append(_redact_secret(block_msg, api_key)[:200])
                            fb_detail = f"（{': '.join(parts_fb)}）"
                    raise _make_agent_error(
                        "AGENT_INVALID_JSON",
                        f"Gemini API 响应缺少 candidates{fb_detail}",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )
                cand0 = candidates[0]
                gemini_finish_reason = str(cand0.get("finishReason") or "").strip()
                gemini_finish_message = str(cand0.get("finishMessage") or "").strip()
                content = cand0.get("content")
                raw_parts = content.get("parts") if isinstance(content, dict) else None
                if not isinstance(raw_parts, list):
                    fin_detail = ""
                    if gemini_finish_reason or gemini_finish_message:
                        parts_fin = []
                        if gemini_finish_reason:
                            parts_fin.append(f"finishReason={gemini_finish_reason}")
                        if gemini_finish_message:
                            parts_fin.append(_redact_secret(gemini_finish_message, api_key)[:200])
                        fin_detail = f"（{': '.join(parts_fin)}）"
                    raise _make_agent_error(
                        "AGENT_INVALID_JSON",
                        f"Gemini API 响应缺少 content.parts{fin_detail}",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )

                func_calls = [
                    p
                    for p in raw_parts
                    if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
                ]
                if not func_calls:
                    raw_output_text = _extract_gemini_text(raw_parts)
                    break

                if turn_no >= max_turns:
                    raise _make_agent_error(
                        "AGENT_MAX_TURNS",
                        f"Agent 工具调用超过最大轮次限制（{max_turns} 轮）",
                        failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
                    )

                # Echo full model parts verbatim to preserve thoughtSignature & parallel functionCall.
                contents.append({"role": "model", "parts": raw_parts})
                user_parts: list[dict[str, Any]] = []
                pending_images = []
                for part in func_calls:
                    fc = part["functionCall"]
                    fc_name = str(fc.get("name") or "")
                    fc_id = fc.get("id")
                    raw_args = fc.get("args")
                    if raw_args is None:
                        parsed_args, arg_err = {}, None
                    elif isinstance(raw_args, dict):
                        parsed_args, arg_err = raw_args, None
                    else:
                        parsed_args, arg_err = _parse_tool_arguments(raw_args)
                    if arg_err or parsed_args is None:
                        result_text, img_item = arg_err, None
                    else:
                        result_text, img_item = execute_sandbox_tool(
                            work_dir,
                            tools,
                            fc_name,
                            parsed_args,
                            images_loaded_so_far=images_loaded,
                        )
                    if img_item is not None:
                        images_loaded += 1
                        pending_images.append(img_item)
                    fr_obj: dict[str, Any] = {
                        "name": fc_name,
                        "response": {"content": result_text},
                    }
                    if isinstance(fc_id, str) and fc_id.strip():
                        fr_obj["id"] = fc_id
                    user_parts.append({"functionResponse": fr_obj})

                for rel_path, data_url in pending_images:
                    parsed_img = _parse_data_url(data_url)
                    if parsed_img is not None:
                        mime, b64_data = parsed_img
                        user_parts.append({"text": f"沙箱图片 `{rel_path}` 内容如下："})
                        user_parts.append({"inlineData": {"mimeType": mime, "data": b64_data}})
                contents.append({"role": "user", "parts": user_parts})

    try:
        output = _parse_structured_json_text(raw_output_text)
    except (ValueError, TypeError) as exc:
        fin_suffix = ""
        if (
            wire_protocol == "gemini_v1beta"
            and gemini_finish_reason
            and gemini_finish_reason.upper() != "STOP"
        ):
            msg_part = (
                f": {_redact_secret(gemini_finish_message, api_key)[:200]}"
                if gemini_finish_message
                else ""
            )
            fin_suffix = f" [finishReason={gemini_finish_reason}{msg_part}]"
        raise _make_agent_error(
            "AGENT_INVALID_JSON",
            f"Agent 未返回合法 JSON 结构化结果: {exc}{fin_suffix}",
            failed_provenance=_failed_prov(usage_acc, _sum_usage_cost(cost_acc)),
        ) from None

    duration_ms = round((time.monotonic() - started) * 1000)
    envelope = {
        "subtype": "success",
        "is_error": False,
        "protocol": wire_protocol,
        "turns": turns_used,
        "structured_output": output,
        "usage": usage_acc,
        "total_cost_usd": _sum_usage_cost(cost_acc),
        "_page_image_count": page_image_count,
        "_images_loaded": images_loaded,
        "_protocol": wire_protocol,
    }
    return envelope, output, final_prompt, execution_id, started_at, duration_ms
