"""Science Library wide-table projection, numeric/unit normalization, and CSV/XLSX export."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter
from xml.sax.saxutils import escape

from . import db, schemas

_SCI_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:[×xX*]\s*10\s*\^?\s*([+-]?\d+)|[eE]([+-]?\d+))?\s*$"
)

_UNIT_MAP = {
    "s cm^-1": "S/cm",
    "s cm-1": "S/cm",
    "s/cm": "S/cm",
    "ms cm^-1": "mS/cm",
    "ms cm-1": "mS/cm",
    "ms/cm": "mS/cm",
    "um": "μm",
    "µm": "μm",
    "μm": "μm",
    "mah g^-1": "mAh/g",
    "mah g-1": "mAh/g",
    "mah/g": "mAh/g",
    "mah cm^-2": "mAh/cm²",
    "mah cm-2": "mAh/cm²",
    "degc": "°C",
    "℃": "°C",
    "°c": "°C",
}


def normalize_unit(unit: str) -> str:
    """Normalize common scientific unit strings into canonical display forms."""
    cleaned = re.sub(r"\s+", " ", (unit or "").strip())
    if not cleaned:
        return ""
    return _UNIT_MAP.get(cleaned.lower(), cleaned)


def normalize_numeric_value(value_text: str, unit: str = "") -> tuple[float | None, str]:
    """Parse scalar or scientific-notation numbers and return (float_or_none, normalized_unit)."""
    norm_unit = normalize_unit(unit)
    raw = (value_text or "").strip().replace("−", "-").replace(",", "")
    if not raw:
        return None, norm_unit
    m = _SCI_RE.match(raw)
    if not m:
        return None, norm_unit
    base = float(m.group(1))
    exp_str = m.group(2) if m.group(2) is not None else m.group(3)
    if exp_str is not None:
        try:
            return base * (10.0 ** int(exp_str)), norm_unit
        except OverflowError:
            return None, norm_unit
    return base, norm_unit


def _safe_spreadsheet_text(val: str) -> str:
    """Neutralize spreadsheet formula-injection prefixes when exporting untrusted text."""
    text = str(val or "")
    if text and text[0] in ("=", "+", "-", "@") and not _SCI_RE.match(text):
        return "'" + text
    return text


def build_library_wide_table(
    conn,
    *,
    domain_code: str = "",
    material_type: str = "",
    metric: str = "",
    query: str = "",
) -> tuple[list[str], list[list[str]]]:
    """Pivot confirmed materials into a sample-per-row wide table ordered by metric frequency."""
    rows = db._confirmed_materials(conn, domain_code=domain_code, material_type=material_type)
    q = query.strip().lower()
    target_metric = schemas.humanize_metric(metric) if metric.strip() else ""

    metric_counts: Counter[str] = Counter()
    sample_records: list[dict] = []

    for row in rows:
        draft = row["three_layer_draft"] or {}
        source_meta = draft.get("source_meta") or {}
        locators = {
            loc["locator_id"]: loc
            for loc in draft.get("locators", [])
            if isinstance(loc, dict) and loc.get("locator_id")
        }
        units = {
            u["unit_id"]: u
            for u in draft.get("study_units", [])
            if isinstance(u, dict) and u.get("unit_id")
        }
        meas_by_sample: dict[tuple[str, str], list[dict]] = {}
        for m in draft.get("measurements", []):
            if not isinstance(m, dict):
                continue
            uid = str(m.get("unit_id", ""))
            sid = str(m.get("sample_id", ""))
            m_name = schemas.humanize_metric(str(m.get("metric", "")).strip())
            if target_metric and m_name != target_metric:
                continue
            meas_by_sample.setdefault((uid, sid), []).append(m)

        for uid, unit in units.items():
            for sample in unit.get("samples", []):
                if not isinstance(sample, dict) or not sample.get("sample_id"):
                    continue
                sid = str(sample["sample_id"])
                sample_meas = meas_by_sample.get((uid, sid), [])
                if target_metric and not sample_meas:
                    continue
                if q:
                    haystack_parts = [
                        row["title"],
                        str(source_meta.get("doi", "")),
                        str(unit.get("question", "")),
                        str(sample.get("name", "")),
                        str(sample.get("composition", "")),
                    ]
                    for m in sample_meas:
                        haystack_parts.extend(
                            [
                                schemas.humanize_metric(str(m.get("metric", ""))),
                                str(m.get("value_text", "")),
                                str(m.get("unit", "")),
                                schemas.humanize_conditions(str(m.get("conditions", ""))),
                            ]
                        )
                    if q not in " ".join(haystack_parts).lower():
                        continue

                cells: dict[str, list[str]] = {}
                pages: set[int] = set()
                for m in sample_meas:
                    m_name = schemas.humanize_metric(str(m.get("metric", "")).strip())
                    if not m_name:
                        continue
                    metric_counts[m_name] += 1
                    num_val, norm_u = normalize_numeric_value(
                        str(m.get("value_text", "")), str(m.get("unit", ""))
                    )
                    val_disp = (
                        f"{num_val:g}"
                        if num_val is not None and abs(num_val) >= 1e-3 and abs(num_val) < 1e6
                        else str(m.get("value_text", "")).strip()
                    )
                    cond_disp = schemas.humanize_conditions(str(m.get("conditions", "")).strip())
                    cell_text = f"{val_disp} {norm_u}".strip()
                    if cond_disp:
                        cell_text = f"{cell_text} [{cond_disp}]"
                    cells.setdefault(m_name, []).append(cell_text)
                    for lid in m.get("locator_ids", []):
                        if lid in locators:
                            pages.add(int(locators[lid]["page"]))

                attrs = sample.get("attributes") or {}
                attr_text = (
                    "；".join(f"{k}: {v}" for k, v in attrs.items())
                    if isinstance(attrs, dict) and attrs
                    else ""
                )
                sample_records.append(
                    {
                        "material_id": row["material_id"],
                        "domain_name": row["domain_name"],
                        "material_type": schemas.MATERIAL_TYPES.get(
                            row["material_type"], row["material_type"]
                        ),
                        "title": row["title"],
                        "doi": str(source_meta.get("doi", "")),
                        "year": str(source_meta.get("year", "")),
                        "venue": str(source_meta.get("venue", "")),
                        "unit_question": str(unit.get("question", "")),
                        "sample_name": str(sample.get("name", sid)),
                        "sample_role": schemas.humanize_role(str(sample.get("role", ""))),
                        "sample_composition": str(sample.get("composition", "")),
                        "sample_attributes": attr_text,
                        "cells": {k: "；".join(v) for k, v in cells.items()},
                        "pages": "、".join(str(p) for p in sorted(pages)),
                    }
                )

    ordered_metrics = [name for name, _ in metric_counts.most_common()]
    fixed_headers = [
        "素材ID",
        "领域",
        "素材类型",
        "文献标题",
        "DOI",
        "发表年份",
        "期刊/来源",
        "研究问题",
        "样品名称",
        "样品角色",
        "样品配方",
        "配方属性",
    ]
    headers = fixed_headers + ordered_metrics + ["页码溯源"]

    table_rows: list[list[str]] = []
    for rec in sample_records:
        row_vals = [
            rec["material_id"],
            rec["domain_name"],
            rec["material_type"],
            rec["title"],
            rec["doi"],
            rec["year"],
            rec["venue"],
            rec["unit_question"],
            rec["sample_name"],
            rec["sample_role"],
            rec["sample_composition"],
            rec["sample_attributes"],
        ]
        row_vals.extend(rec["cells"].get(m_name, "") for m_name in ordered_metrics)
        row_vals.append(rec["pages"])
        table_rows.append(row_vals)
    return headers, table_rows


def render_csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    """Render headers and rows into UTF-8 with BOM CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([_safe_spreadsheet_text(h) for h in headers])
    for row in rows:
        writer.writerow([_safe_spreadsheet_text(cell) for cell in row])
    return buf.getvalue().encode("utf-8-sig")


def _col_letter(idx: int) -> str:
    out = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def render_xlsx_bytes(
    headers: list[str], rows: list[list[str]], *, sheet_name: str = "科学库宽表"
) -> bytes:
    """Render headers and rows into a standards-compliant XLSX workbook using stdlib zipfile."""
    safe_sheet = escape(sheet_name[:31] or "Sheet1")
    all_rows = [headers] + rows
    xml_rows: list[str] = []
    for r_idx, r_vals in enumerate(all_rows, start=1):
        cells_xml: list[str] = []
        for c_idx, val in enumerate(r_vals, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            text = escape(_safe_spreadsheet_text(val))
            cells_xml.append(
                f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'
            )
        xml_rows.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(xml_rows)}</sheetData>"
        "</worksheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{safe_sheet}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return out.getvalue()
