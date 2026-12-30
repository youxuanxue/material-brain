"""Reusable Excel dual-source fusion audit and refusion CLI engine."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from . import agent, db, export, parser, schemas

logger = logging.getLogger(__name__)

_SS_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

# Built-in Excel date/time numFmtIds (ECMA-376)
_EXCEL_DATETIME_FMT_IDS = frozenset(range(14, 23)) | frozenset(range(45, 48))
_DATETIME_CODE_RE = re.compile(r"h:mm|yy|dd", re.IGNORECASE)
_FLOAT_ARTIFACT_RE = re.compile(r"^[+-]?\d+\.\d*(?:0{6,}|9{6,})\d$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")

_UNIT_EXP_RE = re.compile(r"^(.*?(?:cm|m|g|s|L)\s*\^?\s*-)(\d+)$", re.IGNORECASE)
_ZEOLITE_CODE_RE = re.compile(r"^(\d+)([A-Za-z]+)$")
_COMMERCIAL_CODE_RE = re.compile(
    r"^((?:Celgard|Whatman|Nafion|PVDF|PE|PP|PI)[-\s]*)(\d+)$", re.IGNORECASE
)
_NUMERIC_ONLY_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
# Matches <prefix><int><suffix> for embedded or trailing +1 increments (e.g. Al2O4->Al2O5,
# H3O->H4O, E17MMS->E18MMS, HFP content = 6mol% -> HFP content = 7mol%).
_EMBEDDED_INC_RE = re.compile(r"^(.*?)(\d+)([^\d]*)$")
_HAS_LETTER_RE = re.compile(r"[A-Za-z]")
_PHYSICAL_GRADIENT_UNIT_RE = re.compile(
    r"^[\s()\[\]]*(?:nm|um|μm|µm|mm|cm|m|°c|℃|k|h|hr|hrs|min|s|v|mv|mpa|gpa|mah/g|mah\s*g-1|c)[\s()\[\]]*$",
    re.IGNORECASE,
)

_SHRINKAGE_BASIS_RE = re.compile(r"(?:\bMD\b|\bTD\b|\barea\b|纵向|横向|面积)", re.IGNORECASE)
_PLACEHOLDER_META = frozenset({"", "/", "...", "…", "-", "--", "n/a", "na", "none", "null"})
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)

_META_COL_ALIASES = {
    "file name": "file_name",
    "filename": "file_name",
    "文件名": "file_name",
    "doi": "doi",
    "literature title": "title",
    "title": "title",
    "文献标题": "title",
    "论文标题": "title",
    "publication year": "year",
    "year": "year",
    "发表年份": "year",
    "journal": "venue",
    "journal name": "venue",
    "journal title": "venue",
    "venue": "venue",
    "期刊": "venue",
}

_SKIP_AS_MEASUREMENT_HEADERS = frozenset(
    {
        "file name",
        "filename",
        "doi",
        "literature title",
        "title",
        "publication year",
        "year",
        "journal",
        "venue",
        "authors",
        "notes",
        "remark",
        "remarks",
        "unit",
        "单位",
        "material type (bare separator)",
        "material type",
        "bare separator",
        "modified separator",
        "modification type",
        "modification component",
        "binder",
        "filler",
        "solvent",
        "solid-to-liquid ratio",
        "anode",
        "cathode",
        "electrolyte",
        "thermal treatment temperature",
        "temperature",
        "cycle number",
        "cycles",
        "c-rate",
        "current density",
        "test condition",
        "test conditions",
    }
)

_SKIP_DRAG_FILL_HEADERS = frozenset(
    {
        "file name",
        "filename",
        "literature title",
        "title",
        "doi",
        "publication year",
        "year",
        "journal",
        "venue",
        "authors",
        "sample name",
    }
)


@dataclass
class PaperCuratedBundle:
    """Curated Excel rows and preflight warnings grouped by File Name."""

    file_name: str
    curated_meta: dict[str, str]
    rows: list[dict] = field(default_factory=list)
    cleaning_warnings: list[dict] = field(default_factory=list)
    headers: list[str] = field(default_factory=list)


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _clean_numeric_text(raw_val: str, *, is_date_time: bool) -> str:
    text = raw_val.strip()
    if not text or is_date_time:
        return text
    if _FLOAT_ARTIFACT_RE.match(text):
        try:
            return f"{float(text):.12g}"
        except ValueError:
            return text
    return text


def _parse_shared_strings(entries: dict[str, bytes]) -> list[str]:
    ss_bytes = entries.get("xl/sharedStrings.xml")
    if not ss_bytes:
        return []
    root = parser._parse_safe_xml(ss_bytes)
    strings: list[str] = []
    for si in root.findall(f"{_SS_NS}si"):
        strings.append("".join(t.text or "" for t in si.iter(f"{_SS_NS}t")))
    return strings


def _parse_styles(entries: dict[str, bytes]) -> list[tuple[bool, str]]:
    """Return list indexed by cellXf style id -> (is_datetime, format_desc)."""
    st_bytes = entries.get("xl/styles.xml")
    if not st_bytes:
        return []
    root = parser._parse_safe_xml(st_bytes)
    custom_fmts: dict[int, str] = {}
    num_fmts = root.find(f"{_SS_NS}numFmts")
    if num_fmts is not None:
        for nf in num_fmts.findall(f"{_SS_NS}numFmt"):
            try:
                fid = int(nf.attrib.get("numFmtId", "-1"))
            except ValueError:
                continue
            custom_fmts[fid] = nf.attrib.get("formatCode", "")

    xf_styles: list[tuple[bool, str]] = []
    cell_xfs = root.find(f"{_SS_NS}cellXfs")
    if cell_xfs is not None:
        for xf in cell_xfs.findall(f"{_SS_NS}xf"):
            try:
                fid = int(xf.attrib.get("numFmtId", "0"))
            except ValueError:
                fid = 0
            fmt_code = custom_fmts.get(fid, "")
            is_dt = fid in _EXCEL_DATETIME_FMT_IDS or bool(
                fmt_code and _DATETIME_CODE_RE.search(fmt_code)
            )
            desc = fmt_code or f"numFmtId={fid}"
            xf_styles.append((is_dt, desc))
    return xf_styles


def _find_sheet_bytes(entries: dict[str, bytes]) -> bytes:
    if "xl/worksheets/sheet1.xml" in entries:
        return entries["xl/worksheets/sheet1.xml"]
    for name in sorted(entries):
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
            return entries[name]
    raise parser.SourceParseError("XLSX 缺少 xl/worksheets/sheet1.xml")


def _extract_sheet_rows(
    xlsx_path: Path,
) -> list[tuple[int, list[str], dict[int, tuple[str, str]]]]:
    """Return [(excel_row_num, cell_values, {col_idx: (raw_val, fmt_desc)})] for non-empty rows."""
    raw = xlsx_path.read_bytes()
    entries = parser._read_safe_zip(raw, max_entries=1000, max_uncompressed_bytes=50 * 1024 * 1024)
    shared_strings = _parse_shared_strings(entries)
    xf_styles = _parse_styles(entries)
    sheet_root = parser._parse_safe_xml(_find_sheet_bytes(entries))

    sheet_data = sheet_root.find(f"{_SS_NS}sheetData")
    if sheet_data is None:
        return []

    parsed_rows: list[tuple[int, list[str], dict[int, tuple[str, str]]]] = []
    max_col = 0
    for row_idx_fallback, row_el in enumerate(sheet_data.findall(f"{_SS_NS}row"), start=1):
        try:
            excel_row_num = int(row_el.attrib.get("r", str(row_idx_fallback)))
        except ValueError:
            excel_row_num = row_idx_fallback

        row_cells: dict[int, str] = {}
        dt_cells: dict[int, tuple[str, str]] = {}
        next_col = 0
        for c_el in row_el.findall(f"{_SS_NS}c"):
            ref = c_el.attrib.get("r", "")
            m = _CELL_REF_RE.match(ref)
            if m:
                col_idx = _col_letters_to_index(m.group(1))
            else:
                col_idx = next_col
            next_col = col_idx + 1
            if col_idx > max_col:
                max_col = col_idx

            cell_type = c_el.attrib.get("t", "n")
            style_idx_str = c_el.attrib.get("s", "")
            is_dt = False
            fmt_desc = ""
            if style_idx_str.isdigit():
                s_idx = int(style_idx_str)
                if 0 <= s_idx < len(xf_styles):
                    is_dt, fmt_desc = xf_styles[s_idx]

            val = ""
            if cell_type == "inlineStr":
                is_el = c_el.find(f"{_SS_NS}is")
                if is_el is not None:
                    val = "".join(t.text or "" for t in is_el.iter(f"{_SS_NS}t")).strip()
            else:
                v_el = c_el.find(f"{_SS_NS}v")
                raw_v = (v_el.text or "").strip() if v_el is not None else ""
                if cell_type == "s" and raw_v.isdigit():
                    ss_idx = int(raw_v)
                    val = (
                        shared_strings[ss_idx].strip() if 0 <= ss_idx < len(shared_strings) else ""
                    )
                elif cell_type == "b":
                    val = "TRUE" if raw_v == "1" else "FALSE"
                elif cell_type in ("str", "e"):
                    val = raw_v
                else:
                    if is_dt and raw_v:
                        dt_cells[col_idx] = (raw_v, fmt_desc)
                    val = _clean_numeric_text(raw_v, is_date_time=is_dt)
            row_cells[col_idx] = val

        if any(v != "" for v in row_cells.values()):
            width = max(max_col + 1, (max(row_cells.keys()) + 1) if row_cells else 0)
            dense = [row_cells.get(i, "") for i in range(width)]
            parsed_rows.append((excel_row_num, dense, dt_cells))

    width = max((len(r[1]) for r in parsed_rows), default=0)
    for _, dense, _ in parsed_rows:
        if len(dense) < width:
            dense.extend([""] * (width - len(dense)))
    return parsed_rows


def _section_boundaries(headers: list[str]) -> tuple[int, int, int]:
    """Determine (bare_start, mod_form_start, modified_start) column indices."""
    n = len(headers)
    lower = [h.strip().lower() for h in headers]

    bare_start = 8 if n >= 72 else n
    for i, h in enumerate(lower):
        if "bare" in h or h == "material type (bare separator)":
            bare_start = i
            break
    if bare_start == n:
        for i, h in enumerate(lower):
            if i >= 1 and (
                "thickness" in h
                or "porosity" in h
                or "conductivity" in h
                or "shrinkage" in h
                or "uptake" in h
            ):
                bare_start = i
                break

    mod_form_start = 29 if n >= 72 else n
    for i in range(bare_start, n):
        h = lower[i]
        if any(
            k in h
            for k in (
                "modification type",
                "modification component",
                "binder",
                "filler",
                "solid-to-liquid",
            )
        ):
            mod_form_start = i
            break

    modified_start = 51 if n >= 72 else n
    seen_bare: set[str] = set()
    for i in range(bare_start, mod_form_start):
        if lower[i] and lower[i] != "unit":
            seen_bare.add(lower[i])
    for i in range(mod_form_start, n):
        h = lower[i]
        if "modified" in h or (h in seen_bare and h != ""):
            modified_start = i
            break

    return bare_start, mod_form_start, modified_start


def _build_section_dict(
    headers: list[str], values: list[str], start: int, end: int
) -> dict[str, str]:
    """Build a section dict, binding repeated 'Unit' columns to their preceding metric."""
    out: dict[str, str] = {}
    last_metric = ""
    for idx in range(start, min(end, len(headers))):
        h = headers[idx].strip()
        if not h:
            continue
        val = values[idx].strip() if idx < len(values) else ""
        if h.lower() in ("unit", "单位"):
            if last_metric:
                out[f"{last_metric}__unit"] = val
            else:
                out[h] = val
        else:
            out[h] = val
            if h.lower() not in _SKIP_AS_MEASUREMENT_HEADERS:
                last_metric = h
    return out


def _flush_streak(
    warnings: list[dict], streak_kind: str, streak_rows: list[tuple[int, str]], col_name: str
) -> None:
    if not streak_rows:
        return
    min_len = 3 if streak_kind == "temp_seq" else 2
    if len(streak_rows) >= min_len:
        seq_str = " -> ".join(v for _, v in streak_rows[:4])
        if len(streak_rows) > 4:
            seq_str += " -> ..."
        warnings.append(
            {
                "kind": "drag_fill_suspect",
                "row_index": streak_rows[1][0],
                "column": col_name,
                "message": f"疑似 Excel 下拉自动递增填充 ({seq_str})",
                "values": [v for _, v in streak_rows],
            }
        )


def _match_embedded_formula_increment(prev_val: str, cur_val: str) -> bool:
    """Detect +1 increments in chemical formulas, codes, or molar/wt% labels without false positives on physical gradients."""
    m1 = _EMBEDDED_INC_RE.match(prev_val)
    m2 = _EMBEDDED_INC_RE.match(cur_val)
    if not m1 or not m2:
        return False
    p1, n1, s1 = m1.groups()
    p2, n2, s2 = m2.groups()
    if p1 != p2 or s1 != s2:
        return False
    if int(n2) != int(n1) + 1:
        return False
    # Require at least one ASCII letter in prefix so pure numbers or "10 nm" -> "11 nm" are excluded.
    if not _HAS_LETTER_RE.search(p1):
        return False
    # Avoid false positives on experimental particle-size or temperature gradients like "SiO2 (10 nm)" -> "SiO2 (11 nm)".
    if s1 and _PHYSICAL_GRADIENT_UNIT_RE.match(s1):
        return False
    # Require either a non-empty suffix (e.g. H3O->H4O, E17MMS->E18MMS, 6mol%->7mol%)
    # or a multi-char chemical/code prefix (e.g. Al2O4->Al2O5).
    return bool(s1.strip()) or len(p1.strip()) >= 2


def _detect_drag_fill(rows: list[dict], headers: list[str]) -> list[dict]:
    """Detect Excel drag-fill +1 auto-increments across 2+ consecutive rows (3+ for temp)."""
    warnings: list[dict] = []
    if len(rows) < 2:
        return warnings

    for col_idx, header in enumerate(headers):
        h_clean = header.strip()
        h_low = h_clean.lower()
        if not h_clean or h_low in _SKIP_DRAG_FILL_HEADERS:
            continue
        is_temp_col = "temperature" in h_low or "温度" in h_clean
        is_size_col = any(k in h_low for k in ("particle size", "diameter", "粒径"))
        is_unit_col = h_low in ("unit", "单位")

        streak_kind = ""
        streak_rows: list[tuple[int, str]] = []
        prev_val = ""
        prev_row_idx = 0

        for row in rows:
            vals = row["values"]
            cur_val = vals[col_idx].strip() if col_idx < len(vals) else ""
            cur_row_idx = row["row_index"]
            matched_kind = ""

            if prev_val and cur_val and prev_val != cur_val:
                m1 = _UNIT_EXP_RE.match(prev_val)
                m2 = _UNIT_EXP_RE.match(cur_val)
                if (
                    m1
                    and m2
                    and m1.group(1) == m2.group(1)
                    and int(m2.group(2)) == int(m1.group(2)) + 1
                ):
                    matched_kind = "unit_inc"
                elif not is_unit_col:
                    z1, z2 = _ZEOLITE_CODE_RE.match(prev_val), _ZEOLITE_CODE_RE.match(cur_val)
                    c1, c2 = _COMMERCIAL_CODE_RE.match(prev_val), _COMMERCIAL_CODE_RE.match(cur_val)
                    if (
                        z1
                        and z2
                        and z1.group(2) == z2.group(2)
                        and int(z2.group(1)) == int(z1.group(1)) + 1
                    ):
                        matched_kind = "code_inc"
                    elif (
                        c1
                        and c2
                        and c1.group(1).lower() == c2.group(1).lower()
                        and int(c2.group(2)) == int(c1.group(2)) + 1
                    ):
                        matched_kind = "code_inc"
                    elif (
                        not is_size_col
                        and not is_temp_col
                        and _match_embedded_formula_increment(prev_val, cur_val)
                    ):
                        matched_kind = "formula_inc"
                    elif (
                        is_temp_col
                        and _NUMERIC_ONLY_RE.match(prev_val)
                        and _NUMERIC_ONLY_RE.match(cur_val)
                    ):
                        try:
                            if abs(float(cur_val) - float(prev_val) - 1.0) < 1e-6:
                                matched_kind = "temp_seq"
                        except ValueError:
                            pass

            if matched_kind and (not streak_kind or matched_kind == streak_kind):
                if not streak_rows:
                    streak_kind = matched_kind
                    streak_rows = [(prev_row_idx, prev_val), (cur_row_idx, cur_val)]
                else:
                    streak_rows.append((cur_row_idx, cur_val))
            else:
                _flush_streak(warnings, streak_kind, streak_rows, h_clean)
                streak_kind = ""
                streak_rows = []

            prev_val = cur_val
            prev_row_idx = cur_row_idx

        _flush_streak(warnings, streak_kind, streak_rows, h_clean)

    return warnings


def _detect_excel_serials(rows: list[dict], headers: list[str]) -> list[dict]:
    warnings: list[dict] = []
    for row in rows:
        dt_cols = row.get("date_formatted_cols") or {}
        vals = row["values"]
        for col_idx, header in enumerate(headers):
            h_clean = header.strip()
            if not h_clean:
                continue
            val = vals[col_idx].strip() if col_idx < len(vals) else ""
            if not val:
                continue
            if col_idx in dt_cols:
                raw_num, fmt_desc = dt_cols[col_idx]
                warnings.append(
                    {
                        "kind": "excel_serial_format",
                        "row_index": row["row_index"],
                        "column": h_clean,
                        "message": f"单元格被 Excel 格式化为日期/时间 ({fmt_desc})，原始数值 {raw_num}",
                    }
                )
            elif any(k in h_clean.lower() for k in ("ratio", "比例", "固液比")):
                try:
                    num = float(val)
                except ValueError:
                    continue
                if 0 < num < 1 and len(val.split(".")[-1]) >= 5:
                    warnings.append(
                        {
                            "kind": "excel_serial_format",
                            "row_index": row["row_index"],
                            "column": h_clean,
                            "message": f"比例列出现疑似 Excel 时间序列小数 ({val})，可能原为冒号比值",
                        }
                    )
    return warnings


def _split_csv_items(text: str) -> list[str]:
    if not text.strip():
        return []
    return [part.strip() for part in re.split(r"[,，;；]", text) if part.strip()]


def _detect_array_mismatches(rows: list[dict]) -> list[dict]:
    warnings: list[dict] = []
    for row in rows:
        for label, section in (("Bare", row["bare"]), ("Modified", row["modified"])):
            temp_val = ""
            shrink_val = ""
            for k, v in section.items():
                kl = k.lower()
                if "thermal treatment temperature" in kl or kl == "temperature":
                    temp_val = v
                elif "thermal shrinkage" in kl or kl == "shrinkage":
                    shrink_val = v
            t_items = _split_csv_items(temp_val)
            s_items = _split_csv_items(shrink_val)
            if t_items and s_items and len(t_items) != len(s_items):
                warnings.append(
                    {
                        "kind": "array_length_mismatch",
                        "row_index": row["row_index"],
                        "column": f"{label} Thermal Shrinkage",
                        "message": (
                            f"{label} 热处理温度 ({len(t_items)} 项) 与热收缩率 ({len(s_items)} 项) 数量不一致"
                        ),
                    }
                )
    return warnings


def _detect_unit_or_magnitude(rows: list[dict]) -> list[dict]:
    warnings: list[dict] = []
    for row in rows:
        for label, section in (("Bare", row["bare"]), ("Modified", row["modified"])):
            for k, v in section.items():
                if k.endswith("__unit") or not v:
                    continue
                kl = k.lower()
                unit = section.get(f"{k}__unit", "").strip()
                if "conductivity" in kl or "电导率" in k:
                    if unit in ("S", "mS"):
                        warnings.append(
                            {
                                "kind": "unit_or_magnitude_suspect",
                                "row_index": row["row_index"],
                                "column": f"{label} {k} Unit",
                                "message": f"电导率单位 '{unit}' 缺少长度量纲（如 S/cm 或 mS/cm）",
                            }
                        )
                    num, norm_u = export.normalize_numeric_value(v, unit)
                    if num is not None:
                        s_per_cm = (
                            num / 1000.0
                            if norm_u == "mS/cm"
                            else (num if norm_u == "S/cm" else None)
                        )
                        if s_per_cm is not None and s_per_cm > 0.5:
                            warnings.append(
                                {
                                    "kind": "unit_or_magnitude_suspect",
                                    "row_index": row["row_index"],
                                    "column": f"{label} {k}",
                                    "message": f"离子电导率数值 {v} {norm_u} 异常偏高 (> 0.5 S/cm)",
                                }
                            )
                if ("strength" in kl or "强度" in k) and unit == "mPa":
                    warnings.append(
                        {
                            "kind": "unit_or_magnitude_suspect",
                            "row_index": row["row_index"],
                            "column": f"{label} {k} Unit",
                            "message": "力学强度单位疑为大小写笔误 'mPa'（应为 'MPa'）",
                        }
                    )
    return warnings


def _detect_object_ambiguity_warnings(rows: list[dict]) -> list[dict]:
    """Flag Modified porosity/thickness and direction-less Thermal Shrinkage for measurement_object/basis verification."""
    warnings: list[dict] = []
    for row in rows:
        row_idx = row["row_index"]
        modified = row.get("modified") or {}
        for k, v in modified.items():
            if k.endswith("__unit"):
                continue
            val = (v or "").strip()
            if val.lower() in _PLACEHOLDER_META:
                continue
            kl = k.lower()
            if "porosity" in kl or "孔隙率" in k:
                warnings.append(
                    {
                        "kind": "object_ambiguity",
                        "row_index": row_idx,
                        "column": k if "modified" in kl else f"Modified {k}",
                        "message": (
                            f"{k}={val}：请对照 PDF 原文区分 measurement_object（基膜/涂层/复合膜）"
                            "与 measurement_basis（实测口径/计算口径）"
                        ),
                    }
                )
            elif "thickness" in kl or "厚度" in k:
                warnings.append(
                    {
                        "kind": "object_ambiguity",
                        "row_index": row_idx,
                        "column": k if "modified" in kl else f"Modified {k}",
                        "message": (
                            f"{k}={val}：请对照 PDF 原文区分 measurement_object（基膜/涂层/复合膜）"
                            "与 measurement_basis（总厚度/涂层单层厚度）"
                        ),
                    }
                )

        for label, section in (("Bare", row.get("bare") or {}), ("Modified", modified)):
            for k, v in section.items():
                if k.endswith("__unit"):
                    continue
                val = (v or "").strip()
                if val.lower() in _PLACEHOLDER_META:
                    continue
                kl = k.lower()
                if "thermal shrinkage" in kl or kl == "shrinkage" or "热收缩" in k:
                    unit = section.get(f"{k}__unit", "")
                    combined = f"{k} {val} {unit}"
                    if not _SHRINKAGE_BASIS_RE.search(combined):
                        warnings.append(
                            {
                                "kind": "object_ambiguity",
                                "row_index": row_idx,
                                "column": f"{label} {k}",
                                "message": (
                                    f"{label} {k}={val} 缺少 MD/TD/area 口径标记，"
                                    "请对照 PDF 原文确认 measurement_object（基膜/涂层/复合膜）与 measurement_basis"
                                ),
                            }
                        )
    return warnings


def _deduplicate_and_check_meta(
    rows: list[dict], curated_meta: dict[str, str]
) -> tuple[list[dict], list[dict]]:
    warnings: list[dict] = []
    seen_sigs: set[tuple[str, ...]] = set()
    deduped: list[dict] = []
    for row in rows:
        sig = tuple(v.strip() for v in row["values"])
        if sig in seen_sigs:
            warnings.append(
                {
                    "kind": "duplicate_or_missing_meta",
                    "row_index": row["row_index"],
                    "column": "Row",
                    "message": f"第 {row['row_index']} 行与同文献前序行完全重复，已自动去重",
                }
            )
            continue
        seen_sigs.add(sig)
        deduped.append(row)

    first_row_idx = deduped[0]["row_index"] if deduped else 1
    for field_key, label in (
        ("doi", "DOI"),
        ("title", "Literature Title"),
        ("year", "Publication Year"),
    ):
        val = (curated_meta.get(field_key) or "").strip()
        if val.lower() in _PLACEHOLDER_META:
            warnings.append(
                {
                    "kind": "duplicate_or_missing_meta",
                    "row_index": first_row_idx,
                    "column": label,
                    "message": f"文献元数据 {label} 缺失或为占位符 ({val!r})",
                }
            )
    return deduped, warnings


def load_curated_workbook(xlsx_path: Path) -> list[PaperCuratedBundle]:
    """Safely parse curated XLSX workbook using stdlib zipfile+xml.etree and run dirty-data detectors."""
    sheet_rows = _extract_sheet_rows(Path(xlsx_path))
    if not sheet_rows:
        return []

    _, headers, _ = sheet_rows[0]
    bare_start, mod_form_start, modified_start = _section_boundaries(headers)

    grouped: dict[str, list[dict]] = {}
    for excel_row_num, values, dt_cells in sheet_rows[1:]:
        file_name = values[0].strip() if values else ""
        if not file_name:
            continue
        meta_dict: dict[str, str] = {}
        for i in range(0, min(bare_start, len(headers))):
            h_low = headers[i].strip().lower()
            canonical = _META_COL_ALIASES.get(h_low)
            if canonical:
                meta_dict[canonical] = values[i].strip() if i < len(values) else ""
        row_obj = {
            "row_index": excel_row_num,
            "values": values,
            "meta": meta_dict,
            "bare": _build_section_dict(headers, values, bare_start, mod_form_start),
            "modification": _build_section_dict(headers, values, mod_form_start, modified_start),
            "modified": _build_section_dict(headers, values, modified_start, len(headers)),
            "date_formatted_cols": {k: list(v) for k, v in dt_cells.items()},
        }
        grouped.setdefault(file_name, []).append(row_obj)

    bundles: list[PaperCuratedBundle] = []
    for file_name, paper_rows in grouped.items():
        curated_meta = {"file_name": file_name, "doi": "", "title": "", "year": "", "venue": ""}
        for r in paper_rows:
            for k in ("doi", "title", "year", "venue"):
                v = (r["meta"].get(k) or "").strip()
                if not curated_meta[k] and v.lower() not in _PLACEHOLDER_META:
                    if k == "doi":
                        v = _DOI_PREFIX_RE.sub("", v).strip()
                    curated_meta[k] = v

        deduped_rows, meta_warnings = _deduplicate_and_check_meta(paper_rows, curated_meta)
        warnings: list[dict] = []
        warnings.extend(meta_warnings)
        warnings.extend(_detect_drag_fill(deduped_rows, headers))
        warnings.extend(_detect_excel_serials(deduped_rows, headers))
        warnings.extend(_detect_array_mismatches(deduped_rows))
        warnings.extend(_detect_unit_or_magnitude(deduped_rows))
        warnings.extend(_detect_object_ambiguity_warnings(deduped_rows))

        bundles.append(
            PaperCuratedBundle(
                file_name=file_name,
                curated_meta=curated_meta,
                rows=deduped_rows,
                cleaning_warnings=warnings,
                headers=headers,
            )
        )
    return bundles


def build_reference_payload(
    bundle: PaperCuratedBundle,
    *,
    si_pdf_path: Path | None = None,
    main_page_count: int | None = None,
) -> dict[str, Any]:
    """Build the 7-key JSONB reference_payload structure matching production dual_fusion materials."""
    page_base = int(main_page_count) if main_page_count is not None else 0
    si_file_name: str | None = None
    si_pages_list: list[str] = []

    if si_pdf_path is not None:
        si_path = Path(si_pdf_path)
        si_file_name = si_path.name
        if si_path.is_file():
            raw_si_pages, _ = parser.parse_source_bytes(si_path.name, si_path.read_bytes())
            _, _, si_pages_list, page_base = parser.merge_main_and_si_pages(
                [""] * page_base, raw_si_pages, si_path.name
            )

    return {
        "fusion_mode": "dual_fusion",
        "curated_meta": bundle.curated_meta,
        "curated_rows": bundle.rows,
        "cleaning_warnings": bundle.cleaning_warnings,
        "si_file_name": si_file_name,
        "main_page_count": page_base,
        "si_pages": si_pages_list,
    }


def _fetch_domain_materials(conn, domain_code: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT DISTINCT m.material_id, m.domain_code, m.title, m.file_name, m.file_sha256,
               m.origin_kind, m.status, m.revision, m.reference_payload, m.three_layer_draft,
               m.audit_report, m.created_at, m.updated_at
          FROM materials m
         WHERE m.status != 'deleted'
           AND (
                m.domain_code = %s
                OR EXISTS (
                    SELECT 1 FROM material_domains md
                     WHERE md.material_id = m.material_id AND md.domain_code = %s
                )
           )
         ORDER BY m.created_at ASC, m.material_id ASC
        """,
        (domain_code, domain_code),
    ).fetchall()
    return [dict(r) for r in rows]


def _index_bundles(
    bundles: list[PaperCuratedBundle],
) -> tuple[dict[str, PaperCuratedBundle], dict[str, PaperCuratedBundle]]:
    exact: dict[str, PaperCuratedBundle] = {}
    lower: dict[str, PaperCuratedBundle] = {}
    for b in bundles:
        exact[b.file_name] = b
        lower[b.file_name.lower()] = b
    return exact, lower


def _match_bundle(
    file_name: str,
    exact: dict[str, PaperCuratedBundle],
    lower: dict[str, PaperCuratedBundle],
) -> PaperCuratedBundle | None:
    if not file_name:
        return None
    return exact.get(file_name) or lower.get(file_name.lower())


def _extract_drag_fill_suspects(bundle: PaperCuratedBundle) -> list[str]:
    suspects: list[str] = []
    for w in bundle.cleaning_warnings:
        if w.get("kind") != "drag_fill_suspect":
            continue
        vals = w.get("values") or []
        if len(vals) >= 2:
            # First value in streak may be the genuine source row; subsequent values are suspected drag-fill.
            for v in vals[1:]:
                if v and v not in suspects:
                    suspects.append(v)
    return suspects


def _is_dual_fused(mat: dict) -> bool:
    ref = mat.get("reference_payload")
    draft = mat.get("three_layer_draft")
    return (
        isinstance(ref, dict)
        and ref.get("fusion_mode") == "dual_fusion"
        and bool(ref.get("curated_rows"))
        and isinstance(draft, dict)
        and bool(draft)
    )


def audit_fusion_coverage(
    conn, xlsx_path: Path, *, domain_code: str = "separator-coating"
) -> dict[str, Any]:
    """Audit DB materials against curated Excel workbook and classify fusion coverage."""
    bundles = load_curated_workbook(Path(xlsx_path))
    exact_bundles, lower_bundles = _index_bundles(bundles)
    materials = _fetch_domain_materials(conn, domain_code)

    matched_bundle_names: set[str] = set()
    unfused_materials: list[dict[str, Any]] = []
    fused_with_warnings: list[dict[str, Any]] = []
    healthy_fused_count = 0

    for mat in materials:
        bundle = _match_bundle(mat.get("file_name") or "", exact_bundles, lower_bundles)
        if bundle is None:
            continue
        matched_bundle_names.add(bundle.file_name)

        if not _is_dual_fused(mat):
            unfused_materials.append(
                {
                    "material_id": mat["material_id"],
                    "file_name": mat["file_name"],
                    "title": mat["title"],
                    "status": mat["status"],
                    "origin_kind": mat["origin_kind"],
                    "excel_rows": len(bundle.rows),
                }
            )
            continue

        draft = mat.get("three_layer_draft") or {}
        measurements = draft.get("measurements") or []
        reasons: list[str] = []

        suspects = _extract_drag_fill_suspects(bundle)
        if suspects:
            draft_text = json.dumps(draft, ensure_ascii=False)
            residual = [s for s in suspects if s in draft_text]
            if residual:
                reasons.append(f"residual_drag_fill:{','.join(residual[:5])}")

        if len(bundle.rows) > 0 and (
            len(measurements) == 0
            or (len(bundle.rows) >= 2 and len(measurements) < len(bundle.rows))
        ):
            reasons.append(f"low_measurement_count:{len(measurements)}<{len(bundle.rows)}")

        if reasons:
            fused_with_warnings.append(
                {
                    "material_id": mat["material_id"],
                    "file_name": mat["file_name"],
                    "title": mat["title"],
                    "status": mat["status"],
                    "measurement_count": len(measurements),
                    "excel_rows": len(bundle.rows),
                    "reasons": reasons,
                }
            )
        else:
            healthy_fused_count += 1

    unmatched_in_excel = [
        {
            "file_name": b.file_name,
            "title": b.curated_meta.get("title", ""),
            "excel_rows": len(b.rows),
            "cleaning_warnings_count": len(b.cleaning_warnings),
        }
        for b in bundles
        if b.file_name not in matched_bundle_names
    ]

    return {
        "domain_code": domain_code,
        "excel_papers": len(bundles),
        "unfused_materials": unfused_materials,
        "fused_with_warnings": fused_with_warnings,
        "unmatched_in_excel": unmatched_in_excel,
        "healthy_fused_count": healthy_fused_count,
    }


def _draft_metrics(draft: dict | None) -> dict[str, Any]:
    if not isinstance(draft, dict) or not draft:
        return {
            "samples": 0,
            "measurements": 0,
            "findings": 0,
            "locators": 0,
            "observations_count": 0,
            "evidence_quality_ratio": 0.0,
            "speculation_overrated_count": 0,
            "vendor_spec_or_text_reported_count": 0,
            "ingredient_properties_count": 0,
            "approx_or_numeric_count": 0,
        }

    diag_fn = getattr(schemas, "diagnose_step_a_quality", None)
    diag_stats: dict[str, Any] = {}
    if callable(diag_fn):
        try:
            diag_res = diag_fn(draft)
            if isinstance(diag_res, dict) and isinstance(diag_res.get("stats"), dict):
                diag_stats = diag_res["stats"]
        except Exception:
            diag_stats = {}

    units = draft.get("study_units") if isinstance(draft.get("study_units"), list) else []
    measurements = draft.get("measurements") if isinstance(draft.get("measurements"), list) else []
    findings = draft.get("findings") if isinstance(draft.get("findings"), list) else []
    observations = draft.get("observations") if isinstance(draft.get("observations"), list) else []
    locators = draft.get("locators") if isinstance(draft.get("locators"), list) else []

    samples = sum(
        len(u.get("samples") or [])
        for u in units
        if isinstance(u, dict) and isinstance(u.get("samples"), list)
    )

    observations_count = (
        int(diag_stats["observations_count"])
        if "observations_count" in diag_stats
        else len(observations)
    )

    if "evidence_quality_ratio" in diag_stats:
        evidence_quality_ratio = float(diag_stats["evidence_quality_ratio"])
    elif findings:
        grounded = sum(
            1
            for f in findings
            if isinstance(f, dict)
            and (
                f.get("evidence_basis") == "experimental"
                or (
                    not f.get("evidence_basis")
                    and (f.get("measurement_ids") or f.get("observation_ids"))
                )
            )
        )
        evidence_quality_ratio = round(grounded / len(findings), 4)
    else:
        evidence_quality_ratio = 0.0

    if "speculation_overrated_count" in diag_stats:
        speculation_overrated_count = int(diag_stats["speculation_overrated_count"])
    else:
        speculation_overrated_count = sum(
            1
            for f in findings
            if isinstance(f, dict)
            and str(f.get("claim_type") or "").strip() == "author_speculation"
            and str(f.get("assessment") or "").strip() == "supported"
        )

    if "vendor_spec_or_text_reported_count" in diag_stats:
        vendor_spec_or_text_reported_count = int(diag_stats["vendor_spec_or_text_reported_count"])
    else:
        vendor_spec_or_text_reported_count = sum(
            1
            for item in (*measurements, *observations)
            if isinstance(item, dict)
            and str(item.get("data_origin") or "").strip() in ("vendor_spec", "text_reported")
        )

    if "ingredient_properties_count" in diag_stats:
        ingredient_properties_count = int(diag_stats["ingredient_properties_count"])
    else:
        top_props = draft.get("ingredient_properties")
        ingredient_properties_count = len(top_props) if isinstance(top_props, list) else 0
        for u in units:
            if not isinstance(u, dict):
                continue
            for s in u.get("samples") or []:
                if not isinstance(s, dict):
                    continue
                s_props = s.get("ingredient_properties")
                if isinstance(s_props, list):
                    ingredient_properties_count += len(s_props)
                for ing in s.get("ingredients") or []:
                    if not isinstance(ing, dict):
                        continue
                    for key in ("properties", "ingredient_properties"):
                        ing_props = ing.get(key)
                        if isinstance(ing_props, list):
                            ingredient_properties_count += len(ing_props)

    if "approx_or_numeric_count" in diag_stats:
        approx_or_numeric_count = int(diag_stats["approx_or_numeric_count"])
    else:
        approx_or_numeric_count = sum(
            1
            for item in (*measurements, *observations)
            if isinstance(item, dict)
            and str(item.get("value_kind") or "").strip().lower()
            in ("approx", "approximate", "numeric")
        )

    return {
        "samples": samples,
        "measurements": len(measurements),
        "findings": len(findings),
        "locators": len(locators),
        "observations_count": observations_count,
        "evidence_quality_ratio": evidence_quality_ratio,
        "speculation_overrated_count": speculation_overrated_count,
        "vendor_spec_or_text_reported_count": vendor_spec_or_text_reported_count,
        "ingredient_properties_count": ingredient_properties_count,
        "approx_or_numeric_count": approx_or_numeric_count,
    }


def _count_pages_in_markdown(parsed_markdown: str) -> int:
    if not parsed_markdown:
        return 0
    return len(re.findall(r"(?m)^##\s*Page\s+\d+\b", parsed_markdown))


def _apply_item_to_db(conn, item: dict[str, Any]) -> str:
    """Idempotently apply a single refusion result inside the caller's DB transaction, preserving status."""
    mat_id = item["material_id"]
    expected_sha = item.get("file_sha256", "")
    row = conn.execute(
        """
        SELECT material_id, file_sha256, origin_kind, status, revision, reference_payload, three_layer_draft
          FROM materials
         WHERE material_id = %s AND status != 'deleted'
        """,
        (mat_id,),
    ).fetchone()
    if row is None:
        return "skipped_missing"
    if row["file_sha256"] != expected_sha:
        return "skipped_sha_mismatch"

    ref_payload = item.get("reference_payload")
    is_dual = item.get("origin_kind") == "dual_fusion" or (
        isinstance(ref_payload, dict) and bool(ref_payload.get("curated_rows"))
    )
    target_origin_kind = "dual_fusion" if is_dual else ""

    if (
        row["three_layer_draft"] == item["three_layer_draft"]
        and row["reference_payload"] == item["reference_payload"]
        and (not target_origin_kind or row.get("origin_kind") == target_origin_kind)
    ):
        return "skipped_idempotent"

    expected_rev = item.get("expected_revision")
    if expected_rev is not None and row["revision"] != expected_rev:
        return "skipped_stale_revision"

    cur = conn.execute(
        """
        UPDATE materials
           SET title = COALESCE(NULLIF(%s, ''), title),
               parsed_markdown = COALESCE(NULLIF(%s, ''), parsed_markdown),
               origin_kind = COALESCE(NULLIF(%s, ''), origin_kind),
               reference_payload = %s,
               three_layer_draft = %s,
               audit_report = %s,
               revision = revision + 1,
               updated_at = clock_timestamp()
         WHERE material_id = %s AND file_sha256 = %s
        """,
        (
            item.get("title") or "",
            item.get("parsed_markdown") or "",
            target_origin_kind,
            Jsonb(item["reference_payload"]),
            Jsonb(item["three_layer_draft"]),
            Jsonb(item["audit_report"]),
            mat_id,
            expected_sha,
        ),
    )
    return "applied" if cur.rowcount == 1 else "skipped_missing"


def apply_refusion_bundle(
    conn, bundle_path: Path, *, actor: str = "system-refusion"
) -> dict[str, Any]:
    """Verify material_id + file_sha256 and idempotently apply a refusion JSON bundle in one transaction."""
    payload = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    items = payload.get("items") or []
    stats = {
        "actor": actor,
        "total": len(items),
        "applied": 0,
        "skipped_idempotent": 0,
        "skipped_missing": 0,
        "skipped_sha_mismatch": 0,
        "skipped_stale_revision": 0,
    }
    for item in items:
        outcome = _apply_item_to_db(conn, item)
        stats[outcome] = stats.get(outcome, 0) + 1
    conn.commit()
    return stats


def run_refusion_batch(
    conn_factory: Callable[[], Any],
    xlsx_path: Path,
    *,
    domain_code: str = "separator-coating",
    si_dir: Path | None = None,
    material_ids: list[str] | None = None,
    only_unfused: bool = True,
    refine_mode: str = "fast",
    concurrency: int = 3,
    export_bundle: Path | None = None,
    dry_run: bool = False,
    runner: Callable[..., tuple[dict, dict]] | None = None,
) -> dict[str, Any]:
    """Concurrently run dual-source refusion on matched materials, tracking before/after metrics."""
    bundles = load_curated_workbook(Path(xlsx_path))
    exact_bundles, lower_bundles = _index_bundles(bundles)
    si_corpus = parser.discover_pdf_corpus(Path(si_dir)) if si_dir else {}
    target_id_set = set(material_ids) if material_ids else None

    with conn_factory() as conn:
        domain_info = db.get_domain(conn, domain_code)
        settings = db.load_model_settings(conn, include_secret=True)
        candidates = _fetch_domain_materials(conn, domain_code)

        targets: list[tuple[dict, PaperCuratedBundle]] = []
        for mat in candidates:
            if target_id_set is not None and mat["material_id"] not in target_id_set:
                continue
            bundle = _match_bundle(mat.get("file_name") or "", exact_bundles, lower_bundles)
            if bundle is None:
                continue
            if only_unfused and _is_dual_fused(mat):
                continue
            full_mat = db.get_material(conn, mat["material_id"], include_bytes=True)
            targets.append((full_mat, bundle))

    if dry_run:
        return {
            "dry_run": True,
            "domain_code": domain_code,
            "target_count": len(targets),
            "targets": [
                {
                    "material_id": m["material_id"],
                    "file_name": m["file_name"],
                    "status": m["status"],
                    "revision": m["revision"],
                    "metrics_before": _draft_metrics(m.get("three_layer_draft")),
                }
                for m, _ in targets
            ],
            "results": [],
            "succeeded": 0,
            "failed": 0,
        }

    def _process_one(mat: dict, bundle: PaperCuratedBundle) -> dict[str, Any]:
        mat_copy = dict(mat)
        existing_ref = (
            mat_copy.get("reference_payload")
            if isinstance(mat_copy.get("reference_payload"), dict)
            else {}
        )
        main_page_count = existing_ref.get("main_page_count")
        if not main_page_count:
            main_page_count = _count_pages_in_markdown(mat_copy.get("parsed_markdown") or "")

        si_pair = si_corpus.get(mat_copy.get("file_name") or "")
        si_pdf = si_pair.get("si") if si_pair else None
        parsed_md_override = ""

        if si_pdf is not None and not existing_ref.get("si_pages"):
            raw_bytes = mat_copy.get("file_bytes")
            if raw_bytes:
                main_pages, _ = parser.parse_source_bytes(mat_copy["file_name"], bytes(raw_bytes))
                si_pages, _ = parser.parse_source_bytes(si_pdf.name, si_pdf.read_bytes())
                _, parsed_md_override, _, main_page_count = parser.merge_main_and_si_pages(
                    main_pages, si_pages, si_pdf.name
                )
                mat_copy["parsed_markdown"] = parsed_md_override

        ref_payload = build_reference_payload(
            bundle,
            si_pdf_path=si_pdf,
            main_page_count=main_page_count,
        )
        if existing_ref.get("si_pages") and not ref_payload.get("si_pages"):
            ref_payload["si_file_name"] = existing_ref.get("si_file_name")
            ref_payload["si_pages"] = existing_ref.get("si_pages")

        mat_copy["reference_payload"] = ref_payload
        metrics_before = _draft_metrics(mat_copy.get("three_layer_draft"))

        pipeline_kwargs: dict[str, Any] = {
            "run_options": {"refine_mode": refine_mode, "dual_fusion": True},
        }
        if runner is not None:
            pipeline_kwargs["runner"] = runner

        draft, audit_report, _ = agent.run_material_pipeline(
            mat_copy,
            domain_info,
            settings,
            **pipeline_kwargs,
        )
        metrics_after = _draft_metrics(draft)

        return {
            "material_id": mat["material_id"],
            "file_name": mat["file_name"],
            "file_sha256": mat["file_sha256"],
            "created_at": mat["created_at"].isoformat()
            if hasattr(mat.get("created_at"), "isoformat")
            else str(mat.get("created_at") or ""),
            "domain_codes": list(mat.get("domain_codes") or [mat["domain_code"]]),
            "origin_kind": (
                "dual_fusion" if ref_payload.get("curated_rows") else mat.get("origin_kind", "")
            ),
            "status": mat["status"],
            "expected_revision": mat["revision"],
            "title": draft.get("title") or mat["title"],
            "parsed_markdown": parsed_md_override,
            "reference_payload": ref_payload,
            "three_layer_draft": draft,
            "audit_report": audit_report,
            "metrics_before": metrics_before,
            "metrics_after": metrics_after,
        }

    bundle_items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    max_workers = max(1, min(concurrency, len(targets) or 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(_process_one, mat, bundle): mat["material_id"] for mat, bundle in targets
        }
        for fut in concurrent.futures.as_completed(future_map):
            mid = future_map[fut]
            try:
                bundle_items.append(fut.result())
            except Exception as exc:
                logger.exception("refusion failed for %s", mid)
                errors.append({"material_id": mid, "error": str(exc)})

    bundle_items.sort(key=lambda x: x["material_id"])
    apply_stats: dict[str, Any] | None = None

    if export_bundle is not None:
        out_path = Path(export_bundle)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "domain_code": domain_code,
                    "xlsx_path": str(xlsx_path),
                    "generated_at": datetime.now(UTC).isoformat(),
                    "items": bundle_items,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    elif bundle_items:
        with conn_factory() as conn:
            apply_stats = {"applied": 0, "skipped_idempotent": 0}
            for item in bundle_items:
                outcome = _apply_item_to_db(conn, item)
                apply_stats[outcome] = apply_stats.get(outcome, 0) + 1
            conn.commit()

    return {
        "dry_run": False,
        "domain_code": domain_code,
        "target_count": len(targets),
        "succeeded": len(bundle_items),
        "failed": len(errors),
        "errors": errors,
        "export_bundle": str(export_bundle) if export_bundle is not None else None,
        "apply_stats": apply_stats,
        "results": [
            {
                "material_id": item["material_id"],
                "file_name": item["file_name"],
                "status": item["status"],
                "metrics_before": item["metrics_before"],
                "metrics_after": item["metrics_after"],
            }
            for item in bundle_items
        ],
    }
