"""Multi-source parser (PDF/Markdown/Text/HTML/URL) and read-only sandbox builder."""

from __future__ import annotations

import hashlib
import html
import io
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

MAX_FETCH_BYTES = 10 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 15


class SourceParseError(ValueError):
    """Raised when an uploaded file or URL cannot be safely fetched or parsed."""


def _is_forbidden_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_public_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SourceParseError("仅支持有效的 http/https 公开链接")
    if parsed.username or parsed.password:
        raise SourceParseError("链接中不得包含凭据信息")
    host = parsed.hostname
    if host.lower() in ("localhost", "localhost.localdomain"):
        raise SourceParseError("禁止访问本地或内网地址")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise SourceParseError(f"无法解析链接主机名: {host}") from exc
    for info in infos:
        ip_text = info[4][0]
        if _is_forbidden_ip(ip_text):
            raise SourceParseError(f"禁止访问内网或保留地址 ({ip_text})")
    return cleaned


def _format_table(rows: list[list[str | None]]) -> str:
    cleaned = [[(cell or "").replace("\n", " ").strip() for cell in row] for row in rows if row]
    if not cleaned:
        return ""
    width = max(len(r) for r in cleaned)
    padded = [r + [""] * (width - len(r)) for r in cleaned]
    header = "| " + " | ".join(padded[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(row) + " |" for row in padded[1:]]
    return "\n".join([header, sep, *body])


def parse_pdf_bytes(raw: bytes) -> list[str]:
    pages: list[str] = []
    try:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                parts: list[str] = []
                text = (page.extract_text() or "").strip()
                if text:
                    parts.append(text)
                for table in page.extract_tables() or []:
                    md = _format_table(table)
                    if md:
                        parts.append("\n[表格]\n" + md)
                pages.append(
                    f"## Page {idx}\n\n" + ("\n\n".join(parts) if parts else "(本页无可读文本)")
                )
        if pages:
            return pages
    except (OSError, ValueError, RuntimeError):
        pages = []

    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(raw)
        for idx in range(len(doc)):
            textpage = doc[idx].get_textpage()
            text = (textpage.get_text_range() or "").strip()
            pages.append(f"## Page {idx + 1}\n\n" + (text or "(本页无可读文本)"))
        if pages:
            return pages
    except Exception as exc:
        raise SourceParseError("PDF 解析失败，请确认文件未损坏或未加密") from exc
    raise SourceParseError("PDF 未包含可解析页面")


def strip_html(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _split_text_pages(text: str, chars_per_page: int = 4000) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return ["## Page 1\n\n(空内容)"]
    if len(stripped) <= chars_per_page:
        return [f"## Page 1\n\n{stripped}"]
    pages: list[str] = []
    pos = 0
    page_no = 1
    while pos < len(stripped):
        end = min(len(stripped), pos + chars_per_page)
        if end < len(stripped):
            newline = stripped.rfind("\n", pos, end)
            if newline > pos + chars_per_page // 2:
                end = newline
        chunk = stripped[pos:end].strip()
        if chunk:
            pages.append(f"## Page {page_no}\n\n{chunk}")
            page_no += 1
        pos = end
    return pages or ["## Page 1\n\n(空内容)"]


def parse_source_bytes(filename: str, raw: bytes, content_type: str = "") -> tuple[list[str], str]:
    suffix = Path(filename or "").suffix.lower()
    is_pdf = suffix == ".pdf" or "pdf" in content_type.lower() or raw[:5] == b"%PDF-"
    if is_pdf:
        pages = parse_pdf_bytes(raw)
        return pages, "\n\n---\n\n".join(pages)
    decoded = raw.decode("utf-8", errors="replace")
    if suffix in (".html", ".htm") or "html" in content_type.lower():
        decoded = strip_html(decoded)
    pages = _split_text_pages(decoded)
    return pages, "\n\n---\n\n".join(pages)


def fetch_url_source(url: str) -> tuple[str, bytes, list[str], str]:
    safe_url = validate_public_url(url)
    req = urllib.request.Request(safe_url, headers={"User-Agent": "MaterialBrain/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
            final_url = resp.geturl()
            validate_public_url(final_url)
            ctype = resp.headers.get("Content-Type", "")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FETCH_BYTES:
                    raise SourceParseError("链接响应超过 10 MB 上限")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except SourceParseError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SourceParseError(f"抓取链接失败: {exc}") from exc

    name = Path(urlsplit(safe_url).path).name or "remote-source.txt"
    pages, fulltext = parse_source_bytes(name, raw, content_type=ctype)
    return name, raw, pages, fulltext


def build_readonly_sandbox(
    root: Path,
    *,
    metadata: dict,
    fulltext: str,
    pages: list[str] | None = None,
    extra_files: dict[str, object] | None = None,
) -> Path:
    """Populate a read-only source/ directory inside the agent sandbox."""
    source_dir = root / "source"
    pages_dir = source_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    meta_file = source_dir / "metadata.json"
    meta_file.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

    full_file = source_dir / "fulltext.md"
    full_file.write_text(fulltext, encoding="utf-8")

    page_list = pages if pages else _split_text_pages(fulltext)
    for idx, page_text in enumerate(page_list, start=1):
        pfile = pages_dir / f"page-{idx:03d}.md"
        pfile.write_text(page_text, encoding="utf-8")
        os.chmod(pfile, 0o444)

    for rel, content in (extra_files or {}).items():
        target = source_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        text = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, indent=2)
        )
        target.write_text(text, encoding="utf-8")
        os.chmod(target, 0o444)

    os.chmod(meta_file, 0o444)
    os.chmod(full_file, 0o444)
    return source_dir


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
