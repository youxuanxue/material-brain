"""Dual-source fusion import engine: curated Excel + PDF/SI corpus -> MaterialBrain."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import db, export, parser, schemas

_SS_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

# Built-in Excel date/time numFmtIds (ECMA-376)
_EXCEL_DATETIME_FMT_IDS = frozenset(range(14, 23)) | frozenset(range(45, 48))
_DATETIME_CODE_RE = re.compile(r"h:mm|yy|dd", re.IGNORECASE)
_FLOAT_ARTIFACT_RE = re.compile(r"^[+-]?\d+\.\d*(?:0{6,}|9{6,})\d$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")

_FORMULA_INCREMENT_RE = re.compile(r"^([A-Za-z0-9\-/\s]*?[A-Za-z])(\d+)$")
_UNIT_EXP_RE = re.compile(r"^(.*?(?:cm|m|g|s|L)\s*\^?\s*-)(\d+)$", re.IGNORECASE)
_ZEOLITE_CODE_RE = re.compile(r"^(\d+)([A-Za-z]+)$")
_COMMERCIAL_CODE_RE = re.compile(
    r"^((?:Celgard|Whatman|Nafion|PVDF|PE|PP|PI)[-\s]*)(\d+)$", re.IGNORECASE
)
_NUMERIC_ONLY_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

_PLACEHOLDER_META = frozenset({"", "/", "...", "…", "-", "--", "n/a", "na", "none", "null"})

_SI_SUFFIX_RE = re.compile(r"^(.+?)[-_]si$", re.IGNORECASE)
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

_METRIC_HEADER_MAP = {
    "thickness": "隔膜厚度",
    "separator thickness": "隔膜厚度",
    "bare separator thickness": "基底厚度",
    "coating thickness": "涂层厚度",
    "porosity": "孔隙率",
    "electrolyte uptake": "吸液率",
    "uptake": "吸液率",
    "ionic conductivity": "离子电导率",
    "conductivity": "离子电导率",
    "thermal shrinkage": "热收缩率",
    "shrinkage": "热收缩率",
    "tensile strength": "拉伸强度",
    "puncture strength": "穿刺强度",
    "contact angle": "接触角",
    "specific discharge capacity": "放电比容量",
    "discharge capacity": "放电比容量",
    "initial discharge capacity": "首次放电比容量",
    "capacity retention": "容量保持率",
    "coulombic efficiency": "库仑效率",
    "gurley value": "透气度",
    "macmullin number": "MacMullin数",
    "li+ transference number": "锂离子迁移数",
    "transference number": "锂离子迁移数",
    "electrochemical stability window": "电化学稳定窗口",
    "elongation at break": "断裂伸长率",
    "young's modulus": "杨氏模量",
}

_CONDITION_HINTS = {
    "thermal treatment temperature": "热处理温度",
    "temperature": "测试温度",
    "cycle number": "循环圈数",
    "cycles": "循环圈数",
    "c-rate": "倍率",
    "current density": "电流密度",
}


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
            }
        )


def _detect_drag_fill(rows: list[dict], headers: list[str]) -> list[dict]:
    warnings: list[dict] = []
    if len(rows) < 2:
        return warnings

    for col_idx, header in enumerate(headers):
        h_clean = header.strip()
        if not h_clean or h_clean.lower() in ("file name", "filename", "literature title", "doi"):
            continue
        is_temp_col = "temperature" in h_clean.lower() or "温度" in h_clean
        is_unit_col = h_clean.lower() in ("unit", "单位")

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
                # 1. Unit exponent increment: mS cm-1 -> mS cm-2
                m1 = _UNIT_EXP_RE.match(prev_val)
                m2 = _UNIT_EXP_RE.match(cur_val)
                if (
                    m1
                    and m2
                    and m1.group(1) == m2.group(1)
                    and int(m2.group(2)) == int(m1.group(2)) + 1
                ):
                    matched_kind = "unit_inc"
                # 2. Zeolite / commercial code: 4A -> 5A, Celgard 2400 -> Celgard 2401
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
                    else:
                        # 3. Chemical formula: Al2O3 -> Al2O4, H2O -> H3O (or H2O -> H2O2 not +1)
                        f1 = _FORMULA_INCREMENT_RE.match(prev_val)
                        f2 = _FORMULA_INCREMENT_RE.match(cur_val)
                        if (
                            f1
                            and f2
                            and f1.group(1) == f2.group(1)
                            and int(f2.group(2)) == int(f1.group(2)) + 1
                            and not _NUMERIC_ONLY_RE.match(prev_val)
                            and len(f1.group(1)) >= 2
                        ):
                            matched_kind = "formula_inc"
                        # 4. Constant treatment temperature +1: 109 -> 110 -> 111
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
    """Safely parse curated 72-column XLSX workbook and run 5 preflight dirty-data detectors."""
    sheet_rows = _extract_sheet_rows(xlsx_path)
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

        # Keep date_formatted_cols JSON-friendly while preserving raw info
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


def _find_field(d: dict[str, str], *keywords: str) -> str:
    for k, v in d.items():
        if not v or k.endswith("__unit"):
            continue
        kl = k.lower()
        if any(kw in kl for kw in keywords):
            return v.strip()
    return ""


def classify_sample_facets(row: dict, *, is_bare: bool) -> tuple[str, str]:
    """Map curated row fields into canonical Chinese (process_route, material_family)."""
    bare = row.get("bare") or {}
    mod = row.get("modification") or {}

    bare_type = _find_field(bare, "material type", "bare separator", "substrate")
    mod_type = _find_field(mod, "modification type", "method", "process")
    mod_comp = _find_field(mod, "modification component", "coating", "modifier")
    filler = _find_field(mod, "filler", "ceramic", "particle")
    binder = _find_field(mod, "binder", "polymer")

    if is_bare:
        bt_low = bare_type.lower()
        if "pp/pe/pp" in bt_low or "trilayer" in bt_low or "celgard 23" in bt_low:
            family = "聚烯烃三层基膜 (PP/PE/PP)"
        elif (
            "pp" in bt_low
            or "polypropylene" in bt_low
            or "celgard 24" in bt_low
            or "celgard 25" in bt_low
        ):
            family = "聚烯烃基膜 (PP)"
        elif "pe" in bt_low or "polyethylene" in bt_low:
            family = "聚烯烃基膜 (PE)"
        elif "cellulose" in bt_low or "纤维素" in bt_low:
            family = "纤维素基膜"
        elif "pi" in bt_low or "polyimide" in bt_low or "聚酰亚胺" in bt_low:
            family = "聚酰亚胺 (PI) 基膜"
        elif "pvdf" in bt_low:
            family = "PVDF 基膜"
        elif "nonwoven" in bt_low or "无纺布" in bt_low or "pet" in bt_low:
            family = "无纺布基膜"
        else:
            family = bare_type or "商业隔膜基膜"
        return "基膜对照", family

    mt_low = mod_type.lower()
    if any(k in mt_low for k in ("ald", "cvd", "pvd", "vapor", "sputter", "气相沉积", "原子层")):
        route = "气相沉积涂覆"
    elif any(k in mt_low for k in ("electrospin", "electrospun", "nanofiber", "静电纺丝")):
        route = "静电纺丝"
    elif any(k in mt_low for k in ("graft", "plasma", "radiation", "接枝", "等离子")):
        route = "化学接枝"
    elif any(k in mt_low for k in ("gel", "gpe", "凝胶")):
        route = "凝胶复合膜"
    elif any(
        k in mt_low
        for k in (
            "phase",
            "nips",
            "tips",
            "self-standing",
            "free-standing",
            "相分离",
            "相转化",
            "自支撑",
        )
    ):
        route = "相分离自支撑膜"
    elif (
        any(k in mt_low for k in ("blend", "hybrid", "composite", "共混", "杂化"))
        and "coat" not in mt_low
        and "涂" not in mt_low
    ):
        route = "有机-无机共混复合"
    else:
        route = "表面涂覆"

    comp_all = " ".join(x for x in (mod_comp, filler, binder) if x).lower()
    if any(
        k in comp_all
        for k in (
            "al2o3",
            "sio2",
            "tio2",
            "zro2",
            "mgo",
            "bati",
            "llzo",
            "ceramic",
            "氧化铝",
            "二氧化硅",
            "陶瓷",
        )
    ):
        family = "无机陶瓷复合"
    elif any(k in comp_all for k in ("zeolite", "4a", "5a", "13x", "zsm", "沸石", "分子筛")):
        family = "分子筛/沸石复合"
    elif any(k in comp_all for k in ("mof", "zif", "uio", "cof", "金属有机框架")):
        family = "MOF/COF 复合"
    elif any(
        k in comp_all
        for k in ("go", "rgo", "graphene", "cnt", "mxene", "carbon", "石墨烯", "碳纳米管")
    ):
        family = "二维材料/碳基复合"
    elif any(k in comp_all for k in ("cellulose", "chitosan", "lignin", "纤维素", "壳聚糖")):
        family = "纤维素/生物质复合"
    elif any(k in comp_all for k in ("pvdf", "pi", "pmma", "pan", "peo", "pda", "poly", "聚")):
        family = "聚合物功能复合"
    else:
        family = mod_comp or filler or binder or "复合改性隔膜"

    return route, family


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


def _format_composition(row: dict, *, is_bare: bool) -> str:
    bare = row.get("bare") or {}
    mod = row.get("modification") or {}
    parts: list[str] = []
    bare_type = _find_field(bare, "material type", "bare separator")
    if bare_type:
        parts.append(f"基膜: {bare_type}")
    if not is_bare:
        for label, kw in (
            ("改性方式", ("modification type",)),
            ("改性组分", ("modification component",)),
            ("粘结剂", ("binder",)),
            ("填料", ("filler",)),
            ("溶剂", ("solvent",)),
            ("固液比", ("solid-to-liquid",)),
        ):
            val = _find_field(mod, *kw)
            if val:
                parts.append(f"{label}: {val}")
    for label, kw in (("负极", ("anode",)), ("正极", ("cathode",)), ("电解液", ("electrolyte",))):
        val = _find_field(mod, *kw) or _find_field(bare, *kw)
        if val:
            parts.append(f"{label}: {val}")
    return "；".join(parts) or ("商业隔膜基膜" if is_bare else "改性复合隔膜")


def _extract_conditions(row: dict, section: dict[str, str]) -> str:
    mod = row.get("modification") or {}
    conds: list[str] = []
    for k, v in section.items():
        if not v or k.endswith("__unit"):
            continue
        kl = k.lower()
        for hint_k, zh_label in _CONDITION_HINTS.items():
            if hint_k in kl and "thermal treatment" not in kl:
                unit = section.get(f"{k}__unit", "").strip()
                conds.append(f"{zh_label} {v}{(' ' + unit) if unit else ''}".strip())
                break
    for zh_label, kw in (
        ("正极", ("cathode",)),
        ("负极", ("anode",)),
        ("电解液", ("electrolyte",)),
    ):
        val = _find_field(mod, *kw)
        if val:
            conds.append(f"{zh_label}: {val}")
    return "；".join(dict.fromkeys(conds))


def _canonical_metric_name(header: str) -> str:
    hl = header.strip().lower()
    if hl in _METRIC_HEADER_MAP:
        return _METRIC_HEADER_MAP[hl]
    for k, v in _METRIC_HEADER_MAP.items():
        if k in hl:
            return v
    return schemas.humanize_metric(header.strip())


def build_fallback_three_layer(bundle: PaperCuratedBundle) -> tuple[dict, dict]:
    """Deterministically build (three_layer_doc, audit_report) for papers missing PDFs."""
    meta = bundle.curated_meta
    title = meta.get("title") or bundle.file_name
    source_meta = {
        "original_title": meta.get("title") or "",
        "doi": meta.get("doi") or "",
        "year": meta.get("year") or "",
        "venue": meta.get("venue") or "",
    }

    samples: list[dict] = []
    sample_index: dict[tuple[str, str, str], str] = {}
    measurements: list[dict] = []
    locators: list[dict] = []

    def _get_or_add_sample(name: str, role: str, composition: str, route: str, family: str) -> str:
        key = (name, role, composition)
        if key in sample_index:
            return sample_index[key]
        sid = f"s-{len(samples) + 1}"
        sample_index[key] = sid
        samples.append(
            {
                "sample_id": sid,
                "name": name,
                "role": role,
                "composition": composition,
                "process_route": route,
                "material_family": family,
            }
        )
        return sid

    for r_idx, row in enumerate(bundle.rows, start=1):
        loc_id = f"loc-{r_idx}"
        bare_name = _find_field(row["bare"], "material type", "bare separator") or "基膜对照"
        mod_comp = _find_field(
            row["modification"], "modification component", "filler", "modification type"
        )
        mod_name = f"{bare_name} + {mod_comp}" if mod_comp else f"改性隔膜-{r_idx}"

        bare_comp = _format_composition(row, is_bare=True)
        mod_comp_str = _format_composition(row, is_bare=False)
        bare_route, bare_family = classify_sample_facets(row, is_bare=True)
        mod_route, mod_family = classify_sample_facets(row, is_bare=False)

        bare_sid = _get_or_add_sample(bare_name, "对照组", bare_comp, bare_route, bare_family)
        mod_sid = _get_or_add_sample(mod_name, "实验组", mod_comp_str, mod_route, mod_family)

        locators.append(
            {
                "locator_id": loc_id,
                "page": 1,
                "section": "合伙人定稿结构化表（缺原 PDF 兜底）",
                "quote": f"行 #{row['row_index']}: {bare_name} vs {mod_name}",
                "evidence_role": "contextualizes",
            }
        )

        # Extract bare & modified metrics for this row and compute baseline_delta when paired
        bare_by_metric: dict[str, tuple[str, str]] = {}
        for section, sid, is_bare in (
            (row["bare"], bare_sid, True),
            (row["modified"], mod_sid, False),
        ):
            base_cond = _extract_conditions(row, section)
            temp_list = _split_csv_items(_find_field(section, "thermal treatment temperature"))
            for k, v in section.items():
                if not v or k.endswith("__unit") or k.lower() in _SKIP_AS_MEASUREMENT_HEADERS:
                    continue
                metric = _canonical_metric_name(k)
                raw_unit = section.get(f"{k}__unit", "")
                norm_unit = export.normalize_unit(raw_unit)

                if metric == "热收缩率" and ("," in v or "，" in v):
                    shrink_items = _split_csv_items(v)
                    for idx_s, s_val in enumerate(shrink_items):
                        t_cond = (
                            f"热处理温度 {temp_list[idx_s]} °C" if idx_s < len(temp_list) else ""
                        )
                        cond = "；".join(x for x in (t_cond, base_cond) if x)
                        measurements.append(
                            {
                                "measurement_id": f"m-{len(measurements) + 1}",
                                "unit_id": "unit-1",
                                "sample_id": sid,
                                "metric": metric,
                                "value_text": s_val,
                                "unit": norm_unit or "%",
                                "conditions": cond,
                                "baseline_delta": "",
                                "locator_ids": [loc_id],
                            }
                        )
                    continue

                delta = ""
                if is_bare:
                    bare_by_metric[metric] = (v, norm_unit)
                elif metric in bare_by_metric:
                    b_val, b_unit = bare_by_metric[metric]
                    b_num, b_u = export.normalize_numeric_value(b_val, b_unit)
                    m_num, m_u = export.normalize_numeric_value(v, norm_unit)
                    if (
                        b_num is not None
                        and m_num is not None
                        and (b_u == m_u or not b_u or not m_u)
                    ):
                        diff = m_num - b_num
                        sign = "+" if diff >= 0 else ""
                        u_disp = m_u or b_u
                        delta = f"{sign}{diff:.4g}{(' ' + u_disp) if u_disp else ''}".strip()

                measurements.append(
                    {
                        "measurement_id": f"m-{len(measurements) + 1}",
                        "unit_id": "unit-1",
                        "sample_id": sid,
                        "metric": metric,
                        "value_text": v,
                        "unit": norm_unit,
                        "conditions": base_cond,
                        "baseline_delta": delta,
                        "locator_ids": [loc_id],
                    }
                )

    if not locators:
        locators.append(
            {
                "locator_id": "loc-1",
                "page": 1,
                "section": "合伙人定稿结构化表（缺原 PDF 兜底）",
                "quote": f"文献 {bundle.file_name} 离线整理表记录",
                "evidence_role": "contextualizes",
            }
        )
    if not samples:
        samples.append(
            {
                "sample_id": "s-1",
                "name": bundle.file_name,
                "role": "实验组",
                "composition": "离线整理表未提供详细配方",
                "process_route": "表面涂覆",
                "material_family": "复合改性隔膜",
            }
        )

    doc = {
        "title": title,
        "abstract_zh": (
            f"本文（{bundle.file_name}）由离线人工整理表兜底导入，共包含 {len(bundle.rows)} 条实验记录、"
            f"{len(samples)} 个样品及 {len(measurements)} 条实测性能数据；缺少原始 PDF 全文与图表定位。"
        ),
        "source_meta": source_meta,
        "study_units": [
            {
                "unit_id": "unit-1",
                "ordinal": 1,
                "question": f"评估「{title}」中改性隔膜相对基膜的物化与电化学性能变化",
                "design": "基于离线人工整理表的基膜对照与改性隔膜性能对比",
                "summary": f"汇总 {len(samples)} 个样品与 {len(measurements)} 条定量性能记录",
                "limit_text": "本文缺少原始 PDF 全文，当前结构化数据由离线人工整理表兜底生成，未经原文图表与页码锚点复核。",
                "samples": samples,
            }
        ],
        "measurements": measurements,
        "findings": [],
        "locators": locators,
    }

    errors = schemas.validate_three_layer(doc)
    if errors:
        raise ValueError("兜底三层结构校验失败: " + "；".join(errors))

    flagged_items = [
        {
            "target_id": f"row-{w['row_index']}",
            "issue": f"[{w['kind']}] {w['column']}: {w['message']}",
            "page": 1,
            "suggested_fix": "请对照原始文献核实并修正",
        }
        for w in bundle.cleaning_warnings
    ]
    precision = max(0.5, round(1.0 - 0.05 * len(flagged_items), 3)) if flagged_items else 1.0
    audit_report = {
        "schema_valid": True,
        "closure_errors": [],
        "auto_refined_rounds": 0,
        "precision_rate": precision,
        "recall_rate": 0.7,
        "summary": (
            f"缺原 PDF 兜底导入：由离线人工整理表直接生成（{len(flagged_items)} 条数据清洗提示）。"
        ),
        "flagged_items": flagged_items,
        "missed_candidates": [
            {
                "description": "缺少原始 PDF 全文与图表，未提取 L2 机理解释与原文页码锚点",
                "page": 1,
                "quote": bundle.file_name,
            }
        ],
    }
    return doc, audit_report


def run_dual_source_import(
    conn,
    *,
    excel_path: Path,
    pdf_dir: Path,
    domain_code: str = "separator-coating",
    actor: str = "researcher",
    mode: str = "thorough",
    limit: int = 0,
    stage_only: bool = False,
    confirm_fallback: bool = False,
    dry_run: bool = False,
) -> dict:
    """Import curated Excel + PDF/SI corpus into MaterialBrain with per-paper isolation."""
    bundles = load_curated_workbook(excel_path)
    pdf_corpus = discover_pdf_corpus(pdf_dir)

    existing_shas: set[str] = set()
    existing_names: set[str] = set()
    if not dry_run:
        db.get_domain(conn, domain_code)
        existing_shas = {
            r["file_sha256"]
            for r in conn.execute(
                "SELECT file_sha256 FROM materials WHERE status != 'deleted' AND file_sha256 != ''"
            ).fetchall()
        }
        existing_names = {
            r["file_name"]
            for r in conn.execute(
                "SELECT file_name FROM materials WHERE domain_code = %s AND status != 'deleted' AND file_name != ''",
                (domain_code,),
            ).fetchall()
        }

    matched_pdfs = 0
    merged_si_pdfs = 0
    fallback_no_pdf = 0
    queued = 0
    staged = 0
    fallback_imported = 0
    skipped_dup = 0
    failed = 0
    failed_items: list[dict[str, str]] = []
    warning_counts: Counter[str] = Counter()
    warning_papers = 0

    for bundle in bundles:
        processed = queued + staged + fallback_imported
        if limit and limit > 0 and processed >= limit:
            break

        if bundle.cleaning_warnings:
            warning_papers += 1
            for w in bundle.cleaning_warnings:
                warning_counts[w["kind"]] += 1

        pdf_pair = pdf_corpus.get(bundle.file_name)
        if pdf_pair and pdf_pair.get("main") is not None:
            matched_pdfs += 1
            main_pdf = pdf_pair["main"]
            si_pdf = pdf_pair.get("si")
            if si_pdf is not None:
                merged_si_pdfs += 1

            if dry_run:
                if stage_only:
                    staged += 1
                else:
                    queued += 1
                continue

            try:
                raw_main = main_pdf.read_bytes()
                sha = parser.sha256_bytes(raw_main)
                if sha in existing_shas or main_pdf.name in existing_names:
                    skipped_dup += 1
                    continue

                main_pages, parsed_md = parser.parse_source_bytes(main_pdf.name, raw_main)
                main_page_count = len(main_pages)
                si_pages_list: list[str] = []
                if si_pdf is not None:
                    si_pages, _ = parser.parse_source_bytes(si_pdf.name, si_pdf.read_bytes())
                    _, parsed_md, si_pages_list, main_page_count = merge_main_and_si_pages(
                        main_pages, si_pages, si_pdf.name
                    )

                ref_payload = {
                    "fusion_mode": "dual_fusion",
                    "curated_meta": bundle.curated_meta,
                    "curated_rows": bundle.rows,
                    "cleaning_warnings": bundle.cleaning_warnings,
                    "si_file_name": si_pdf.name if si_pdf else None,
                    "main_page_count": main_page_count,
                    "si_pages": si_pages_list,
                }
                title = bundle.curated_meta.get("title") or main_pdf.stem
                doi = bundle.curated_meta.get("doi") or ""
                source_uri = f"https://doi.org/{doi}" if doi and not doi.startswith("http") else doi
                mat = db.create_material(
                    conn,
                    domain_code=domain_code,
                    material_type="paper",
                    origin_kind="dual_fusion",
                    title=title,
                    source_uri=source_uri,
                    file_name=main_pdf.name,
                    file_sha256=sha,
                    file_bytes=raw_main,
                    parsed_markdown=parsed_md,
                    created_by=actor,
                    status="draft" if stage_only else "running",
                    reference_payload=ref_payload,
                )
                if stage_only:
                    staged += 1
                else:
                    db.enqueue_run(
                        conn,
                        "material_extract",
                        mat["material_id"],
                        mat["revision"],
                        actor,
                        run_options={"refine_mode": mode, "dual_fusion": True},
                    )
                    queued += 1
                existing_shas.add(sha)
                existing_names.add(main_pdf.name)
                conn.commit()
            except Exception as exc:
                conn.rollback()
                failed += 1
                failed_items.append({"file_name": bundle.file_name, "error": str(exc)})
        else:
            fallback_no_pdf += 1
            try:
                doc, audit = build_fallback_three_layer(bundle)
                if dry_run:
                    fallback_imported += 1
                    continue
                if bundle.file_name in existing_names:
                    skipped_dup += 1
                    continue

                ref_payload = {
                    "fusion_mode": "offline_curated",
                    "curated_meta": bundle.curated_meta,
                    "curated_rows": bundle.rows,
                    "cleaning_warnings": bundle.cleaning_warnings,
                    "si_file_name": None,
                    "main_page_count": 0,
                    "si_pages": [],
                }
                doi = bundle.curated_meta.get("doi") or ""
                source_uri = f"https://doi.org/{doi}" if doi and not doi.startswith("http") else doi
                db.create_material(
                    conn,
                    domain_code=domain_code,
                    material_type="paper",
                    origin_kind="offline_curated",
                    title=doc["title"],
                    source_uri=source_uri,
                    file_name=bundle.file_name,
                    file_sha256="",
                    file_bytes=None,
                    parsed_markdown=doc["abstract_zh"],
                    created_by=actor,
                    status="confirmed" if confirm_fallback else "waiting_human",
                    reference_payload=ref_payload,
                    three_layer_draft=doc,
                    audit_report=audit,
                    confirmed_by=actor if confirm_fallback else None,
                )
                existing_names.add(bundle.file_name)
                conn.commit()
                fallback_imported += 1
            except Exception as exc:
                if not dry_run and conn is not None:
                    conn.rollback()
                failed += 1
                failed_items.append({"file_name": bundle.file_name, "error": str(exc)})

    return {
        "total_papers": len(bundles),
        "matched_pdfs": matched_pdfs,
        "merged_si_pdfs": merged_si_pdfs,
        "fallback_no_pdf": fallback_no_pdf,
        "queued": queued,
        "staged": staged,
        "fallback_imported": fallback_imported,
        "skipped_dup": skipped_dup,
        "failed": failed,
        "failed_items": failed_items,
        "warning_counts": dict(warning_counts),
        "warning_papers": warning_papers,
    }
