"""Multi-source parser (PDF/Markdown/Text/HTML/URL) and read-only sandbox builder."""

from __future__ import annotations

import hashlib
import html
import io
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

MAX_FETCH_BYTES = 10 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 15

logger = logging.getLogger(__name__)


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


def neutralize_pdf_outline_pagemode(raw: bytes) -> bytes:
    """Neutralize PDF /PageMode outlines, /OpenAction, and /PageLabels with identical byte length."""
    if not raw:
        return raw
    out = raw
    for pat in (
        rb"/PageMode\s*/UseOutlines",
        rb"/PageMode\s*/UseThumbs",
        rb"/PageMode\s*/FullScreen",
    ):
        out = re.sub(
            pat,
            lambda m: (
                b"/PageMode /UseNone".ljust(len(m.group(0)), b" ")
                if len(m.group(0)) >= len(b"/PageMode /UseNone")
                else b"/PageMode/UseNone".ljust(len(m.group(0)), b" ")
            ),
            out,
        )
    # Neutralize /OpenAction (11B) and /PageLabels (11B) with equal-length unknown keys so xref offsets stay valid
    # and PDF viewers respect URL #page=N physical page numbers instead of jumping back to page 1.
    out = out.replace(b"/OpenAction", b"/OpenActOff")
    out = out.replace(b"/PageLabels", b"/PageLblOff")
    return out


def render_pdf_single_page_png(raw: bytes, page: int, *, scale: float = 2.0) -> tuple[bytes, int]:
    """Render a single 1-indexed PDF page to PNG bytes and return (png_bytes, total_pages)."""
    if not raw:
        raise ValueError("PDF 内容为空")
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(raw)
    try:
        total_pages = len(doc)
        if page < 1 or page > total_pages:
            raise LookupError(f"页码超出范围: {page}（共 {total_pages} 页）")
        bmp = doc[page - 1].render(scale=scale)
        pil_img = bmp.to_pil()
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG", compress_level=6)
        return buf.getvalue(), total_pages
    finally:
        doc.close()


def render_pdf_page_images(
    raw: bytes, *, max_pages: int = 20, scale: float = 1.2
) -> dict[str, bytes]:
    """Render PDF pages to PNG bytes for multimodal chart/figure reading inside sandbox."""
    if not raw:
        return {}
    images: dict[str, bytes] = {}
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(raw)
        count = min(len(doc), max_pages)
        for idx in range(count):
            bmp = doc[idx].render(scale=scale)
            pil_img = bmp.to_pil()
            pil_img = pil_img.quantize(colors=128)
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG", optimize=True)
            images[f"page_images/page-{idx + 1:03d}.png"] = buf.getvalue()
    except Exception as exc:
        logger.warning("render_pdf_page_images failed: %s", exc)
        return {}
    return images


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


def _read_safe_zip(
    raw: bytes,
    *,
    max_entries: int = 500,
    max_uncompressed_bytes: int = 20 * 1024 * 1024,
) -> dict[str, bytes]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise SourceParseError("压缩文档损坏或格式无效") from exc

    entries: dict[str, bytes] = {}
    total_size = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise SourceParseError("压缩文档条目数超过安全上限")
        for info in infos:
            if info.is_dir():
                continue
            if (
                info.file_size > max_uncompressed_bytes
                or total_size + info.file_size > max_uncompressed_bytes
            ):
                raise SourceParseError("压缩文档解压体积超过安全上限")
            data = zf.read(info.filename)
            total_size += len(data)
            if total_size > max_uncompressed_bytes:
                raise SourceParseError("压缩文档解压体积超过安全上限")
            entries[info.filename] = data
    return entries


def _parse_safe_xml(raw: bytes) -> ET.Element:
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
        raise SourceParseError("文档包含不安全的 XML 实体声明")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise SourceParseError("文档 XML 结构解析失败") from exc


def _xml_text(elem: ET.Element) -> str:
    return "".join(elem.itertext()).strip()


def parse_docx_bytes(raw: bytes) -> list[str]:
    entries = _read_safe_zip(raw)
    doc_bytes = entries.get("word/document.xml")
    if not doc_bytes:
        raise SourceParseError("DOCX 缺少 word/document.xml")
    root = _parse_safe_xml(doc_bytes)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = root.find(f"{ns}body")
    if body is None:
        return ["## Page 1\n\n(空文档)"]

    blocks: list[str] = []
    for child in body:
        if child.tag == f"{ns}p":
            txt = "".join(t.text or "" for t in child.iter(f"{ns}t")).strip()
            if txt:
                blocks.append(txt)
        elif child.tag == f"{ns}tbl":
            rows: list[list[str]] = []
            for tr in child.findall(f"{ns}tr"):
                row_cells: list[str] = []
                for tc in tr.findall(f"{ns}tc"):
                    cell_text = " ".join(
                        "".join(t.text or "" for t in p.iter(f"{ns}t")).strip()
                        for p in tc.findall(f"{ns}p")
                    ).strip()
                    row_cells.append(cell_text)
                if any(row_cells):
                    rows.append(row_cells)
            md = _format_table(rows)
            if md:
                blocks.append(md)
    text = "\n\n".join(blocks).strip()
    return _split_text_pages(text) if text else ["## Page 1\n\n(空文档)"]


def _col_index_from_ref(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def parse_xlsx_bytes(raw: bytes) -> list[str]:
    entries = _read_safe_zip(raw)
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in entries:
        sst = _parse_safe_xml(entries["xl/sharedStrings.xml"])
        for si in sst:
            shared_strings.append(_xml_text(si))

    def _sheet_sort_key(path_str: str) -> tuple[int, str]:
        m = re.search(r"(\d+)", Path(path_str).stem)
        return (int(m.group(1)) if m else 0, path_str)

    sheet_names = sorted(
        (
            name
            for name in entries
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        ),
        key=_sheet_sort_key,
    )
    if not sheet_names:
        raise SourceParseError("XLSX 未包含任何工作表")

    pages: list[str] = []
    for idx, sname in enumerate(sheet_names, start=1):
        root = _parse_safe_xml(entries[sname])
        rows: list[list[str]] = []
        for row_el in root.iter():
            if not row_el.tag.endswith("}row") and row_el.tag != "row":
                continue
            row_map: dict[int, str] = {}
            max_col = -1
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                ref = cell.attrib.get("r", "")
                col = _col_index_from_ref(ref) if ref else max_col + 1
                max_col = max(max_col, col)
                ctype = cell.attrib.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = _xml_text(cell)
                else:
                    v_el = next((ch for ch in cell if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    raw_val = (v_el.text or "").strip() if v_el is not None else ""
                    if ctype == "s" and raw_val.isdigit():
                        s_idx = int(raw_val)
                        val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else raw_val
                    else:
                        val = raw_val
                row_map[col] = val
            if max_col >= 0:
                row_list = [row_map.get(c, "") for c in range(max_col + 1)]
                if any(row_list):
                    rows.append(row_list)
        if rows:
            md = _format_table(rows)
            if md:
                pages.append(f"## Page {idx} ({Path(sname).stem})\n\n{md}")
    return pages or ["## Page 1\n\n(空工作簿)"]


def parse_source_bytes(filename: str, raw: bytes, content_type: str = "") -> tuple[list[str], str]:
    suffix = Path(filename or "").suffix.lower()
    is_pdf = suffix == ".pdf" or "pdf" in content_type.lower() or raw[:5] == b"%PDF-"
    if is_pdf:
        pages = parse_pdf_bytes(raw)
        return pages, "\n\n---\n\n".join(pages)
    if suffix == ".docx" or "wordprocessingml" in content_type.lower():
        pages = parse_docx_bytes(raw)
        return pages, "\n\n---\n\n".join(pages)
    if suffix == ".xlsx" or "spreadsheetml" in content_type.lower():
        pages = parse_xlsx_bytes(raw)
        return pages, "\n\n---\n\n".join(pages)
    decoded = raw.decode("utf-8", errors="replace")
    if suffix in (".html", ".htm") or "html" in content_type.lower():
        decoded = strip_html(decoded)
    pages = _split_text_pages(decoded)
    return pages, "\n\n---\n\n".join(pages)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop against SSRF rules before following."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        validate_public_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_url_source(url: str) -> tuple[str, bytes, list[str], str]:
    safe_url = validate_public_url(url)
    req = urllib.request.Request(safe_url, headers={"User-Agent": "MaterialBrain/0.1"})
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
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
    binary_files: dict[str, bytes] | None = None,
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

    for rel, raw_bytes in (binary_files or {}).items():
        target = source_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
        os.chmod(target, 0o444)

    os.chmod(meta_file, 0o444)
    os.chmod(full_file, 0o444)
    return source_dir


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


_SI_SUFFIX_RE = re.compile(r"^(.+?)[-_]si$", re.IGNORECASE)


def discover_pdf_corpus(pdf_dir: Path) -> dict[str, dict[str, Path | None]]:
    """Scan pdf_dir for *.pdf, pairing <stem>-SI.pdf / <stem>_SI.pdf to <stem>.pdf."""
    pdfs = sorted(p for p in pdf_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    by_lower_stem: dict[str, Path] = {p.stem.lower(): p for p in pdfs}

    si_to_main: dict[Path, Path] = {}
    main_to_si: dict[Path, Path] = {}
    for p in pdfs:
        m = _SI_SUFFIX_RE.match(p.stem)
        if m:
            base_stem = m.group(1).lower()
            main_pdf = by_lower_stem.get(base_stem)
            if main_pdf and main_pdf != p:
                si_to_main[p] = main_pdf
                main_to_si[main_pdf] = p

    corpus: dict[str, dict[str, Path | None]] = {}
    for p in pdfs:
        if p in si_to_main:
            continue
        corpus[p.name] = {"main": p, "si": main_to_si.get(p)}
    return corpus


def merge_main_and_si_pages(
    main_pages: list[str], si_pages: list[str], si_name: str
) -> tuple[list[str], str, list[str], int]:
    """Renumber SI pages after main PDF pages and return (merged_pages, fulltext, si_pages_list, main_count)."""
    main_count = len(main_pages)
    renumbered_si: list[str] = []
    for i, raw_page in enumerate(si_pages, start=1):
        body = re.sub(r"^##\s*Page\s+\d+\s*\n*", "", raw_page.strip())
        renumbered_si.append(
            f"## Page {main_count + i} (Supporting Information: {si_name} Page {i})\n\n{body}"
        )
    merged_pages = list(main_pages) + renumbered_si
    merged_fulltext = "\n\n".join(merged_pages)
    return merged_pages, merged_fulltext, renumbered_si, main_count


def pair_uploaded_files(files: list[tuple[str, bytes]]) -> list[dict]:
    """Pair uploaded (filename, raw_bytes) items, merging <stem>-SI.pdf / <stem>_SI.pdf into <stem>.pdf."""
    pdf_by_lower_stem: dict[str, int] = {}
    for idx, (fname, _) in enumerate(files):
        p = Path(fname)
        if p.suffix.lower() == ".pdf":
            pdf_by_lower_stem.setdefault(p.stem.lower(), idx)

    si_to_main_idx: dict[int, int] = {}
    main_to_si_idx: dict[int, int] = {}
    for idx, (fname, _) in enumerate(files):
        p = Path(fname)
        if p.suffix.lower() != ".pdf":
            continue
        m = _SI_SUFFIX_RE.match(p.stem)
        if m:
            base_stem = m.group(1).lower()
            main_idx = pdf_by_lower_stem.get(base_stem)
            if main_idx is not None and main_idx != idx and main_idx not in main_to_si_idx:
                si_to_main_idx[idx] = main_idx
                main_to_si_idx[main_idx] = idx

    paired: list[dict] = []
    for idx, (fname, raw_bytes) in enumerate(files):
        if idx in si_to_main_idx:
            continue
        si_idx = main_to_si_idx.get(idx)
        paired.append(
            {
                "file_name": fname,
                "file_bytes": raw_bytes,
                "si_file_name": files[si_idx][0] if si_idx is not None else None,
                "si_bytes": files[si_idx][1] if si_idx is not None else None,
            }
        )
    return paired
