"""Science Library wide-table projection, numeric/unit normalization, and CSV/XLSX export."""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
from collections import Counter
from xml.sax.saxutils import escape

from . import db, schemas

_SCI_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:[×xX*]\s*10\s*\^?\s*([+-]?\d+)|[eE]([+-]?\d+))?\s*$"
)
_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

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
    "s m^-1": "S/m",
    "s m-1": "S/m",
    "s/m": "S/m",
    "wt%": "wt%",
    "wt.%": "wt%",
    "percent": "%",
    "mg cm^-2": "mg/cm²",
    "mg cm-2": "mg/cm²",
    "mg/cm^2": "mg/cm²",
    "g cm^-3": "g/cm³",
    "g cm-3": "g/cm³",
    "g/cm^3": "g/cm³",
    "mpa": "MPa",
    "kgf cm^-2": "kgf/cm²",
    "kgf cm-2": "kgf/cm²",
    "kgf/cm^2": "kgf/cm²",
    "kgf/cm2": "kgf/cm²",
    "gf mm^-2": "gf/mm²",
    "gf mm-2": "gf/mm²",
    "gf/mil": "gf/mil",
    "n": "N",
    "gf": "gf",
    "s/100ml": "s/100 mL",
    "s/100 ml": "s/100 mL",
    "s 100ml^-1": "s/100 mL",
    "s 100ml-1": "s/100 mL",
    "sec/100ml": "s/100 mL",
    "deg": "°",
    "degree": "°",
    "degrees": "°",
    "nm": "nm",
    "mm": "mm",
    "cm": "cm",
    "n/mm": "N/mm",
    "kn/m": "kN/m",
    "dn·m": "dN·m",
    "dn*m": "dN·m",
    "dn-m": "dN·m",
    "dn/m": "dN/m",
    "n·m": "N·m",
    "n*m": "N·m",
    "lb·in": "lb·in",
    "lbf·in": "lbf·in",
    "lb-in": "lb·in",
    "lbf-in": "lbf·in",
    "kg·m": "kg·m",
    "kgf·m": "kgf·m",
    "kpa": "kPa",
    "gpa": "GPa",
    "pa": "Pa",
    "psi": "psi",
    "bar": "bar",
    "mu": "MU",
    "shore a": "Shore A",
    "shore d": "Shore D",
    "shore oo": "Shore OO",
    "mol/cm^3": "mol/cm³",
    "mol/cm3": "mol/cm³",
    "mol cm^-3": "mol/cm³",
    "mol cm-3": "mol/cm³",
    "mm^3": "mm³",
    "mm3": "mm³",
    "phr": "phr",
    "min": "min",
    "s": "s",
    "h": "h",
}

MAX_INGREDIENT_X_COLS = 16
MAX_PROCESS_X_COLS = 10

_TORQUE_METRIC_HINTS = ("转矩", "torque", "ml", "mh")
_STRESS_METRIC_HINTS = ("强度", "应力", "模量", "stress", "strength", "modulus")


def canonicalize_value_and_unit(
    num_val: float | None, norm_unit: str, *, metric: str = ""
) -> tuple[float | None, str]:
    """Unify equivalent scientific dimensions (e.g. kN/m <-> N/mm, torque -> dN·m, stress -> MPa)."""
    u = norm_unit
    m_low = (metric or "").lower()
    # Exact 1:1 equivalences (safe even when num_val is None)
    if u == "kN/m":
        return num_val, "N/mm"
    if u == "dN/m" and any(tok in m_low for tok in _TORQUE_METRIC_HINTS):
        return num_val, "dN·m"
    if num_val is None:
        return None, u
    # Scaled torque equivalences -> dN·m
    if u == "N·m":
        return round(num_val * 10.0, 6), "dN·m"
    if u in ("lb·in", "lbf·in"):
        return round(num_val * 1.129848, 4), "dN·m"
    if u in ("kg·m", "kgf·m"):
        return round(num_val * 98.0665, 4), "dN·m"
    # Scaled stress/strength equivalences -> MPa
    if u == "psi":
        return round(num_val * 0.00689476, 4), "MPa"
    if u == "kgf/cm²":
        return round(num_val * 0.0980665, 4), "MPa"
    if u == "kPa" and any(tok in m_low for tok in _STRESS_METRIC_HINTS):
        return round(num_val / 1000.0, 6), "MPa"
    if u == "GPa" and any(tok in m_low for tok in _STRESS_METRIC_HINTS):
        return round(num_val * 1000.0, 4), "MPa"
    return num_val, u


# SSOT scale conversions between canonical units already normalized by _UNIT_MAP.
CANONICAL_SCALE_TO_BASE: dict[str, tuple[str, float]] = {
    "S/cm": ("S/cm", 1.0),
    "mS/cm": ("S/cm", 1e-3),
    "S/m": ("S/cm", 1e-2),
    "nm": ("μm", 1e-3),
    "μm": ("μm", 1.0),
    "mm": ("μm", 1e3),
    "cm": ("μm", 1e4),
    "s": ("s", 1.0),
    "min": ("s", 60.0),
    "h": ("s", 3600.0),
    "Pa": ("MPa", 1e-6),
    "kPa": ("MPa", 1e-3),
    "MPa": ("MPa", 1.0),
    "GPa": ("MPa", 1e3),
}


def scale_to_canonical_unit(num_val: float | None, norm_unit: str) -> tuple[float | None, str]:
    """Scale compatible canonical units to a common base unit (e.g. mS/cm -> S/cm, h -> s)."""
    if num_val is not None and norm_unit in CANONICAL_SCALE_TO_BASE:
        base_u, factor = CANONICAL_SCALE_TO_BASE[norm_unit]
        return num_val * factor, base_u
    return num_val, norm_unit


def _format_ingredient_entry(ing: dict) -> str:
    name = str(ing.get("name") or "").strip()
    grade = str(ing.get("grade") or "").strip()
    amt = str(ing.get("amount_text") or "").strip()
    unit = str(ing.get("unit") or "").strip()
    label = name
    if grade and grade.lower() not in name.lower():
        label = f"{name}({grade})" if name else grade
    parts = [p for p in (label, amt) if p]
    if unit and (not amt or unit.lower() not in amt.lower()):
        parts.append(unit)
    prop_parts: list[str] = []
    for prop_item in ing.get("properties") or []:
        if not isinstance(prop_item, dict):
            continue
        p_name = str(prop_item.get("prop") or "").strip()
        p_val = str(prop_item.get("value_text") or "").strip()
        if not p_val and prop_item.get("value_num") is not None:
            p_val = f"{prop_item['value_num']:g}"
        p_unit = str(prop_item.get("unit") or "").strip()
        if p_name and p_val:
            p_str = f"{p_name}: {p_val} {p_unit}".strip() if p_unit else f"{p_name}: {p_val}"
            prop_parts.append(p_str)
    base = " ".join(parts).strip()
    if prop_parts:
        return f"{base} [{', '.join(prop_parts)}]".strip()
    return base


def _format_process_param_entry(pp: dict, *, include_stage: bool = True) -> str:
    stage = str(pp.get("stage") or "").strip()
    param = str(pp.get("param") or "").strip()
    val = str(pp.get("value_text") or "").strip()
    unit = str(pp.get("unit") or "").strip()
    val_part = f"{val} {unit}".strip() if (unit and unit.lower() not in val.lower()) else val
    if include_stage and stage:
        return f"{stage}·{param}: {val_part}".strip(": ")
    return f"{param}: {val_part}".strip(": ")


def normalize_unit(unit: str) -> str:
    """Normalize common scientific unit strings into canonical display forms."""
    cleaned = re.sub(r"\s+", " ", (unit or "").strip())
    if not cleaned:
        return ""
    cleaned = (
        cleaned.replace("⁻¹", "^-1")
        .replace("⁻²", "^-2")
        .replace("⁻³", "^-3")
        .replace("²", "^2")
        .replace("³", "^3")
    )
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
    process_route: str = "",
    query: str = "",
    mode: str = "readable",
) -> tuple[list[str], list[list[str]]]:
    """Pivot confirmed materials into a sample-per-row X+Y modeling wide table."""
    if mode not in ("readable", "ml"):
        raise ValueError(f"不支持的导出模式: {mode}")
    rows = db._confirmed_materials(conn, domain_code=domain_code, material_type=material_type)
    q = query.strip().lower()
    route_filter = process_route.strip()
    target_metric = schemas.humanize_metric(metric) if metric.strip() else ""

    metric_objects: dict[str, set[str]] = {}
    ing_col_counts: Counter[str] = Counter()
    pp_col_counts: Counter[str] = Counter()
    sample_records: list[dict] = []

    for row in rows:
        draft = row["three_layer_draft"] or {}
        source_meta = draft.get("source_meta") or {}
        test_systems = {
            str(ts.get("system_id") or "").strip(): ts
            for ts in draft.get("test_systems", [])
            if isinstance(ts, dict) and str(ts.get("system_id") or "").strip()
        }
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

        # Merge repeated declarations of the same sample_id across study_units within one material
        merged_samples: dict[str, dict] = {}
        for _uid, unit in units.items():
            u_question = str(unit.get("question", "")).strip()
            u_confounders = str(unit.get("confounders") or "").strip()
            u_missing = [
                str(mp).strip() for mp in (unit.get("missing_params") or []) if str(mp).strip()
            ]
            for sample in unit.get("samples", []):
                if not isinstance(sample, dict) or not sample.get("sample_id"):
                    continue
                sid = str(sample["sample_id"]).strip()
                if not sid:
                    continue
                entry = merged_samples.get(sid)
                if entry is None:
                    entry = {
                        "sample_id": sid,
                        "name": str(sample.get("name") or sid).strip(),
                        "role": str(sample.get("role") or "").strip(),
                        "process_route": str(sample.get("process_route") or "").strip(),
                        "material_family": str(sample.get("material_family") or "").strip(),
                        "sample_type": str(sample.get("sample_type") or "").strip(),
                        "composition": str(sample.get("composition") or "").strip(),
                        "ingredients": [],
                        "ing_seen": set(),
                        "process_params": [],
                        "pp_seen": set(),
                        "unit_questions": [],
                        "confounders": [],
                        "missing_params": [],
                    }
                    merged_samples[sid] = entry
                else:
                    cand_comp = str(sample.get("composition") or "").strip()
                    if len(cand_comp) > len(entry["composition"]):
                        entry["composition"] = cand_comp
                    for fld in ("name", "role", "process_route", "material_family", "sample_type"):
                        if not entry[fld] and str(sample.get(fld) or "").strip():
                            entry[fld] = str(sample.get(fld) or "").strip()
                if u_question and u_question not in entry["unit_questions"]:
                    entry["unit_questions"].append(u_question)
                if u_confounders and u_confounders not in entry["confounders"]:
                    entry["confounders"].append(u_confounders)
                for mp in u_missing:
                    if mp not in entry["missing_params"]:
                        entry["missing_params"].append(mp)
                for ing in sample.get("ingredients") or []:
                    if not isinstance(ing, dict) or not str(ing.get("name") or "").strip():
                        continue
                    sig = (
                        str(ing.get("role") or "").strip(),
                        str(ing.get("name") or "").strip(),
                        str(ing.get("grade") or "").strip(),
                        str(ing.get("amount_text") or "").strip(),
                        str(ing.get("unit") or "").strip(),
                    )
                    if sig not in entry["ing_seen"]:
                        entry["ing_seen"].add(sig)
                        entry["ingredients"].append(ing)
                for pp in sample.get("process_params") or []:
                    if not isinstance(pp, dict) or not str(pp.get("param") or "").strip():
                        continue
                    sig = (
                        str(pp.get("stage") or "").strip(),
                        str(pp.get("param") or "").strip(),
                        str(pp.get("value_text") or "").strip(),
                        str(pp.get("unit") or "").strip(),
                    )
                    if sig not in entry["pp_seen"]:
                        entry["pp_seen"].add(sig)
                        entry["process_params"].append(pp)

        meas_by_sample: dict[str, list[dict]] = {}
        for m in draft.get("measurements", []):
            if not isinstance(m, dict):
                continue
            sid = str(m.get("sample_id", "")).strip()
            clean_m, _ = schemas.strip_metric_unit_parens(str(m.get("metric", "")).strip())
            m_name = schemas.humanize_metric(clean_m)
            if target_metric and m_name != target_metric:
                continue
            meas_by_sample.setdefault(sid, []).append(m)

        for sid, sample in merged_samples.items():
            sample_route = sample["process_route"]
            sample_family = sample["material_family"]
            if route_filter and sample_route != route_filter:
                continue
            sample_meas = meas_by_sample.get(sid, [])
            if target_metric and not sample_meas:
                continue
            if q:
                haystack_parts = [
                    row["title"],
                    str(source_meta.get("doi", "")),
                    " ".join(sample["unit_questions"]),
                    sample["name"],
                    sample_route,
                    sample_family,
                    sample["composition"],
                ]
                for ing in sample["ingredients"]:
                    haystack_parts.extend(
                        [
                            str(ing.get("role") or ""),
                            str(ing.get("name") or ""),
                            str(ing.get("grade") or ""),
                            str(ing.get("amount_text") or ""),
                            str(ing.get("unit") or ""),
                        ]
                    )
                    for prop_item in ing.get("properties") or []:
                        if isinstance(prop_item, dict):
                            haystack_parts.extend(
                                [
                                    str(prop_item.get("prop") or ""),
                                    str(prop_item.get("value_text") or ""),
                                    str(prop_item.get("unit") or ""),
                                ]
                            )
                for pp in sample["process_params"]:
                    haystack_parts.extend(
                        [
                            str(pp.get("stage") or ""),
                            str(pp.get("param") or ""),
                            str(pp.get("value_text") or ""),
                            str(pp.get("unit") or ""),
                        ]
                    )
                for m in sample_meas:
                    clean_m, _ = schemas.strip_metric_unit_parens(str(m.get("metric", "")))
                    origin = schemas.infer_data_origin(m)
                    m_obj_raw = str(m.get("measurement_object") or "").strip()
                    ts_id = str(m.get("test_system_id") or "").strip()
                    ts_info = test_systems.get(ts_id) or {}
                    haystack_parts.extend(
                        [
                            schemas.humanize_metric(clean_m),
                            str(m.get("value_text", "")),
                            str(m.get("unit", "")),
                            str(m.get("uncertainty") or ""),
                            str(m.get("replicates") or ""),
                            schemas.humanize_conditions(str(m.get("conditions", ""))),
                            schemas.DATA_ORIGIN_LABELS.get(origin, ""),
                            schemas.MEASUREMENT_OBJECT_LABELS.get(m_obj_raw, ""),
                            str(m.get("measurement_basis") or ""),
                            str(ts_info.get("name") or ""),
                        ]
                    )
                if q not in " ".join(haystack_parts).lower():
                    continue

            raw_cells: dict[tuple[str, str], list[str]] = {}
            raw_ml_cells: dict[tuple[str, str], list[tuple[float | None, str, str]]] = {}
            pages: set[int] = set()
            for m in sample_meas:
                clean_m, extracted_u = schemas.strip_metric_unit_parens(
                    str(m.get("metric", "")).strip()
                )
                m_name = schemas.humanize_metric(clean_m)
                if not m_name:
                    continue
                m_obj = str(m.get("measurement_object") or "").strip()
                if m_obj not in schemas.MEASUREMENT_OBJECT_LABELS:
                    m_obj = ""
                if m_obj:
                    metric_objects.setdefault(m_name, set()).add(m_obj)
                raw_val = str(m.get("value_text", "")).strip()
                raw_unit = str(m.get("unit", "")).strip() or extracted_u
                num_val, norm_u = normalize_numeric_value(raw_val, raw_unit)
                if (
                    num_val is None
                    and isinstance(m.get("value_num"), (int, float))
                    and not isinstance(m.get("value_num"), bool)
                ):
                    num_val = float(m["value_num"])
                canon_val, canon_u = canonicalize_value_and_unit(num_val, norm_u, metric=m_name)
                val_disp = (
                    f"{canon_val:g}"
                    if canon_val is not None and abs(canon_val) >= 1e-3 and abs(canon_val) < 1e6
                    else raw_val
                )
                if (
                    m.get("is_approx") is True
                    and val_disp
                    and not val_disp.startswith(("≈", "~", "约"))
                ):
                    val_disp = f"≈{val_disp}"
                cond_disp = schemas.humanize_conditions(str(m.get("conditions", "")).strip())
                origin = schemas.infer_data_origin(m)
                cell_text = f"{val_disp} {canon_u}".strip()
                unc = str(m.get("uncertainty") or "").strip()
                if unc:
                    unc_disp = unc if unc.startswith("±") else f"±{unc}"
                    cell_text = f"{cell_text} ({unc_disp})"
                reps = str(m.get("replicates") or "").strip()
                if reps and reps not in cond_disp:
                    cell_text = f"{cell_text} [{reps}]"
                if origin == "model_predicted":
                    cell_text = f"{cell_text} [模型预测]"
                elif (
                    origin == "plot_estimated"
                    and "图表读数估算" not in cond_disp
                    and "图表估读" not in cond_disp
                ):
                    cell_text = f"{cell_text} [图表估读]"
                elif origin == "derived" and "推导计算" not in cond_disp:
                    cell_text = f"{cell_text} [推导计算]"
                elif (
                    origin == "vendor_spec"
                    and "厂商规格" not in cond_disp
                    and "厂商/材料规格" not in cond_disp
                ):
                    cell_text = f"{cell_text} [厂商/材料规格]"
                elif origin == "text_reported" and "正文报告" not in cond_disp:
                    cell_text = f"{cell_text} [正文报告]"
                basis = str(m.get("measurement_basis") or "").strip()
                if basis and basis not in cond_disp:
                    cell_text = f"{cell_text} [{basis}]"
                ts_id = str(m.get("test_system_id") or "").strip()
                ts_short = ""
                if ts_id and ts_id in test_systems:
                    ts = test_systems[ts_id]
                    ts_short = str(
                        ts.get("name")
                        or schemas.TEST_SYSTEM_TYPE_LABELS.get(str(ts.get("system_type") or ""), "")
                        or ts_id
                    ).strip()
                    if ts_short:
                        cell_text = f"{cell_text} [{ts_short}]"
                if cond_disp:
                    cell_text = f"{cell_text} [{cond_disp}]"
                raw_cells.setdefault((m_name, m_obj), []).append(cell_text)

                ml_num = canon_val if (canon_val is not None and math.isfinite(canon_val)) else None
                prov_parts: list[str] = []
                origin_label = schemas.DATA_ORIGIN_LABELS.get(origin, origin)
                if origin_label:
                    prov_parts.append(origin_label)
                if basis:
                    prov_parts.append(basis)
                if ts_short:
                    prov_parts.append(ts_short)
                if cond_disp:
                    prov_parts.append(cond_disp)
                if unc:
                    prov_parts.append(unc if unc.startswith("±") else f"±{unc}")
                if reps:
                    prov_parts.append(reps)
                if m.get("is_approx") is True:
                    prov_parts.append("约值")
                raw_ml_cells.setdefault((m_name, m_obj), []).append(
                    (ml_num, canon_u, " | ".join(prov_parts))
                )
                for lid in m.get("locator_ids", []):
                    if lid in locators:
                        pages.add(int(locators[lid]["page"]))

            ing_cols: dict[str, list[str]] = {}
            for ing in sample["ingredients"]:
                role = str(ing.get("role") or "").strip()
                name = str(ing.get("name") or "").strip()
                col_key = f"配方·{role}" if role else f"配方·{name}"
                text = _format_ingredient_entry(ing)
                if text:
                    bucket = ing_cols.setdefault(col_key, [])
                    if text not in bucket:
                        bucket.append(text)
            for col_key in ing_cols:
                ing_col_counts[col_key] += 1

            pp_cols: dict[str, list[str]] = {}
            pp_summaries: list[str] = []
            for pp in sample["process_params"]:
                stage = str(pp.get("stage") or "").strip()
                param = str(pp.get("param") or "").strip()
                val = str(pp.get("value_text") or "").strip()
                unit = str(pp.get("unit") or "").strip()
                col_key = f"工艺·{stage}·{param}" if stage else f"工艺·{param}"
                val_text = (
                    f"{val} {unit}".strip() if (unit and unit.lower() not in val.lower()) else val
                )
                if val_text:
                    bucket = pp_cols.setdefault(col_key, [])
                    if val_text not in bucket:
                        bucket.append(val_text)
                summary_part = _format_process_param_entry(pp)
                if summary_part and summary_part not in pp_summaries:
                    pp_summaries.append(summary_part)
            for col_key in pp_cols:
                pp_col_counts[col_key] += 1

            domain_names = row.get("domain_names") or (
                [row["domain_name"]] if row.get("domain_name") else []
            )
            sample_records.append(
                {
                    "material_id": row["material_id"],
                    "domain_name": "、".join(domain_names),
                    "material_type": schemas.MATERIAL_TYPES.get(
                        row["material_type"], row["material_type"]
                    ),
                    "title": row["title"],
                    "doi": str(source_meta.get("doi", "")),
                    "year": str(source_meta.get("year", "")),
                    "venue": str(source_meta.get("venue", "")),
                    "unit_question": "；".join(sample["unit_questions"]),
                    "sample_name": sample["name"],
                    "sample_role": schemas.humanize_role(sample["role"]),
                    "sample_process_route": sample_route,
                    "sample_material_family": sample_family,
                    "sample_composition": sample["composition"],
                    "process_summary": "；".join(pp_summaries),
                    "confounders": "；".join(sample["confounders"]),
                    "missing_params": "；".join(sample["missing_params"]),
                    "ing_cols": {k: "；".join(v) for k, v in ing_cols.items()},
                    "pp_cols": {k: "；".join(v) for k, v in pp_cols.items()},
                    "raw_cells": raw_cells,
                    "raw_ml_cells": raw_ml_cells,
                    "cells": {},
                    "ml_cells": {},
                    "pages": "、".join(str(p) for p in sorted(pages)),
                }
            )

    multi_object_metrics = {m for m, objs in metric_objects.items() if len(objs) >= 2}
    metric_counts: Counter[str] = Counter()
    for rec in sample_records:
        resolved_cells: dict[str, list[str]] = {}
        for (m_name, m_obj), vals in rec.pop("raw_cells").items():
            if m_name in multi_object_metrics and m_obj in schemas.MEASUREMENT_OBJECT_LABELS:
                col_name = f"{m_name}({schemas.MEASUREMENT_OBJECT_LABELS[m_obj]})"
            else:
                col_name = m_name
            metric_counts[col_name] += len(vals)
            resolved_cells.setdefault(col_name, []).extend(vals)
        rec["cells"] = {k: "；".join(v) for k, v in resolved_cells.items()}

        resolved_ml: dict[str, list[tuple[float | None, str, str]]] = {}
        for (m_name, m_obj), entries in rec.pop("raw_ml_cells").items():
            if m_name in multi_object_metrics and m_obj in schemas.MEASUREMENT_OBJECT_LABELS:
                col_name = f"{m_name}({schemas.MEASUREMENT_OBJECT_LABELS[m_obj]})"
            else:
                col_name = m_name
            resolved_ml.setdefault(col_name, []).extend(entries)
        ml_cells: dict[str, tuple[str, str, str]] = {}
        for col_name, entries in resolved_ml.items():
            valid_strs = [f"{v:g}" for v, _, _ in entries if v is not None]
            if len(valid_strs) == len(entries) and len(set(valid_strs)) == 1:
                num_str = valid_strs[0]
            else:
                num_str = ""
            unit_str = "；".join(dict.fromkeys(u for _, u, _ in entries if u))
            prov_str = "；".join(dict.fromkeys(p for _, _, p in entries if p))
            ml_cells[col_name] = (num_str, unit_str, prov_str)
        rec["ml_cells"] = ml_cells

    structured_count = sum(1 for rec in sample_records if rec["ing_cols"] or rec["pp_cols"])
    has_any_process = any(rec["process_summary"] for rec in sample_records)
    min_x_count = (
        max(2, int(structured_count * 0.05)) if (not domain_code and structured_count >= 20) else 1
    )
    ordered_ing_cols = [
        k
        for k, cnt in sorted(ing_col_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt >= min_x_count
    ][:MAX_INGREDIENT_X_COLS]
    ordered_pp_cols = [
        k
        for k, cnt in sorted(pp_col_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt >= min_x_count
    ][:MAX_PROCESS_X_COLS]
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
        "工艺路线",
        "材料体系",
        "样品配方",
    ]
    if has_any_process:
        fixed_headers.append("工艺参数")
    if mode == "ml":
        fixed_headers.extend(["混杂警示", "缺失参数"])
        metric_headers: list[str] = []
        for m_name in ordered_metrics:
            metric_headers.extend(
                [
                    f"{m_name}（数值）",
                    f"{m_name}（单位）",
                    f"{m_name}（来源与口径）",
                ]
            )
    else:
        metric_headers = ordered_metrics
    headers = fixed_headers + ordered_ing_cols + ordered_pp_cols + metric_headers + ["页码溯源"]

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
            rec["sample_process_route"],
            rec["sample_material_family"],
            rec["sample_composition"],
        ]
        if has_any_process:
            row_vals.append(rec["process_summary"])
        if mode == "ml":
            row_vals.extend([rec["confounders"], rec["missing_params"]])
        row_vals.extend(rec["ing_cols"].get(col, "") for col in ordered_ing_cols)
        row_vals.extend(rec["pp_cols"].get(col, "") for col in ordered_pp_cols)
        if mode == "ml":
            for m_name in ordered_metrics:
                row_vals.extend(rec["ml_cells"].get(m_name, ("", "", "")))
        else:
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
            text = escape(_XML_INVALID_RE.sub("", _safe_spreadsheet_text(val)))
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
